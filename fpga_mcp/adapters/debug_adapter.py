"""Local infrastructure adapter driving OpenOCD and RISC-V GDB over GDB/MI.

Implements the DebugAdapter protocol natively on the host OS (macOS/Linux):
  - Spawns `openocd` connected to the FPGA JTAG probe (Artix-7 BSCANE2) and
    waits until its GDB RSP TCP port accepts connections.
  - Spawns `riscv64-elf-gdb --interpreter=mi3 -nx -q` and exchanges structured
    MI commands/responses inline over stdin/stdout pipes using
    `pygdbmi.gdbmiparser.parse_response`.
  - Serializes all operations with `asyncio.Lock` so parallel LLM tool calls
    never interleave commands or race on the GDB pipe.
"""

import asyncio
from collections import deque
import contextlib
from pathlib import Path
import signal
import time
from typing import Any

from pygdbmi.gdbmiparser import parse_response

from fpga_mcp.schemas.models import (
    BreakpointInfo,
    BreakpointRemovalResult,
    DebugSessionInfo,
    DisasmInstruction,
    DisasmResult,
    MemoryReadResult,
    RegisterDump,
    StepMode,
    StopResult,
    TargetState,
)


class LocalOpenOCDGdbAdapter:
    """Stateful local adapter managing an OpenOCD + RISC-V GDB debug session.

    Subprocess handles stay alive in RAM across MCP tool calls for the duration
    of a session (`debug_start_session` -> ... -> `debug_stop_session`).
    """

    # Standard RV32I GPR names (GDB may alias x8 as 'fp' or 's0'; both are listed
    # and filtered against the target's actual register table at runtime).
    _GPR_NAMES: tuple[str, ...] = (
        "zero", "ra", "sp", "gp", "tp",
        "t0", "t1", "t2", "fp", "s0", "s1",
        "a0", "a1", "a2", "a3", "a4", "a5", "a6", "a7",
        "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11",
        "t3", "t4", "t5", "t6", "pc",
    )

    # Key Machine-mode and Debug-mode CSRs exposed by Ibex for fault diagnosis.
    _IBEX_CSR_NAMES: tuple[str, ...] = (
        "mstatus", "mie", "mtvec", "mscratch",
        "mepc", "mcause", "mtval", "mip",
        "mcycle", "minstret", "dcsr", "dpc",
    )

    def __init__(
        self,
        workspace_root: str,
        openocd_bin: str = "openocd",
        gdb_bin: str = "riscv64-elf-gdb",
        gdb_port: int = 3333,
        default_timeout_seconds: float = 15.0,
    ) -> None:
        self._workspace_root = Path(workspace_root).expanduser() if workspace_root else None
        self._openocd_bin = openocd_bin
        self._gdb_bin = gdb_bin
        self._gdb_port = gdb_port
        self._default_timeout = default_timeout_seconds

        # Live OS subprocesses (kept in memory across MCP tool calls).
        self._openocd_proc: asyncio.subprocess.Process | None = None
        self._gdb_proc: asyncio.subprocess.Process | None = None
        # Background task that drains OpenOCD stdout/stderr so its OS pipe never fills up.
        self._openocd_reader_task: asyncio.Task[None] | None = None

        # Ensures strictly one GDB/MI transaction runs at a time (handles parallel LLM calls).
        self._op_lock = asyncio.Lock()
        # Monotonic correlation ID prefixed to every MI command (e.g., `4-break-insert main`).
        self._token: int = 0
        self._state: TargetState = "disconnected"
        # Rolling tail of OpenOCD diagnostics returned on session start/stop or startup errors.
        self._openocd_log: deque[str] = deque(maxlen=80)

    # ------------------------------------------------------------------
    # Process & OpenOCD lifecycle helpers
    # ------------------------------------------------------------------

    def _require_gdb(
        self,
    ) -> tuple[asyncio.subprocess.Process, asyncio.StreamWriter, asyncio.StreamReader]:
        """Guard ensuring both OpenOCD and GDB are alive before any MI I/O.

        Centralizes two jobs for every GDB/MI helper (`_read_mi_record`,
        `_send_mi`, `_exec_and_wait_stop`):
          1. Runtime health check: rejects calls made before `start_session` or
             after either child process crashed (`returncode is not None`),
             returning a clear error message to the LLM instead of pipe crashes.
          2. Static type narrowing: unpacks `self._gdb_proc` and its `stdin` /
             `stdout` streams as guaranteed non-`None` values, eliminating
             repeated `if ... is None` checks or `assert` statements downstream.
        """
        if (
            self._openocd_proc is None
            or self._openocd_proc.returncode is not None
            or self._gdb_proc is None
            or self._gdb_proc.returncode is not None
            or self._gdb_proc.stdin is None
            or self._gdb_proc.stdout is None
        ):
            self._state = "disconnected"
            raise RuntimeError(
                "No active debug session. Call 'debug_start_session' first."
            )
        return self._gdb_proc, self._gdb_proc.stdin, self._gdb_proc.stdout

    async def _terminate_proc(self, proc: asyncio.subprocess.Process | None) -> None:
        """Send SIGTERM and fall back to SIGKILL if the child does not exit in time."""
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass

    async def _cleanup_locked(self) -> None:
        """Tear down GDB, OpenOCD, the log reader task, and in-memory session state.

        Called on explicit `stop_session`, before replacing an existing session,
        and on rollback if `start_session` fails midway.

        Note on naming (`_locked`): the caller MUST already hold `self._op_lock`.
        `asyncio.Lock` is non-reentrant, so re-acquiring it here would deadlock.
        """
        # 1. Graceful GDB shutdown:
        #    If GDB is still running (`returncode is None`) and its stdin pipe is
        #    open, ask it to quit cleanly via GDB/MI so OpenOCD sees a normal TCP
        #    disconnect on port 3333. `contextlib.suppress(Exception)` behaves like
        #    `try / except Exception: pass`: if the pipe is already broken or the
        #    2s timeout expires, we ignore the error and let step 2 force-kill it
        #    without aborting cleanup (which would leave OpenOCD holding the USB).
        if self._gdb_proc and self._gdb_proc.returncode is None and self._gdb_proc.stdin:
            with contextlib.suppress(Exception):
                self._gdb_proc.stdin.write(b"-gdb-exit\n")
                # Flush buffered bytes from Python memory into the OS pipe.
                await self._gdb_proc.stdin.drain()
                # Wait up to 2s for GDB to exit on its own without blocking the loop.
                await asyncio.wait_for(self._gdb_proc.wait(), timeout=2.0)

        # 2. Forced termination fallback (SIGTERM -> SIGKILL after 3s):
        #    No-op for GDB if step 1 already succeeded. OpenOCD is always stopped
        #    AFTER GDB so the socket closes cleanly and the FTDI USB interface is
        #    released promptly.
        await self._terminate_proc(self._gdb_proc)
        await self._terminate_proc(self._openocd_proc)

        # 3. Stop the background asyncio task draining OpenOCD's stdout/stderr:
        #    `.cancel()` schedules an `asyncio.CancelledError` inside the task's
        #    `await stream.readline()`. Awaiting the task ensures it finishes
        #    unwinding before we drop the reference; we suppress `CancelledError`
        #    because we intentionally triggered the cancellation ourselves.
        if self._openocd_reader_task and not self._openocd_reader_task.done():
            self._openocd_reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._openocd_reader_task

        # 4. Reset all in-memory session references so the adapter is clean
        #    for the next `debug_start_session` call.
        self._gdb_proc = None
        self._openocd_proc = None
        self._openocd_reader_task = None
        self._state = "disconnected"

    async def _openocd_reader_loop(self, stream: asyncio.StreamReader) -> None:
        """Continuously drain OpenOCD output into `_openocd_log`.

        Unlike GDB (which stays quiet between commands), OpenOCD emits continuous
        JTAG/polling messages; draining the pipe prevents kernel buffer stalls.
        """
        try:
            while raw := await stream.readline():
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    self._openocd_log.append(line)
        except asyncio.CancelledError:
            raise

    async def _wait_for_openocd_port(self, timeout: float = 6.0) -> None:
        """Wait until OpenOCD finishes JTAG initialization and opens its GDB TCP port.

        Solves a startup race condition in `start_session`: `create_subprocess_exec`
        returns as soon as the OS spawns `openocd`, before it finishes parsing the
        `.cfg` file, claiming the FTDI USB interface, scanning the Artix-7 BSCANE2
        JTAG chain, and binding `localhost:<gdb_port>`. Connecting GDB before that
        completes would fail with `Connection refused`.

        Raises:
            RuntimeError: If OpenOCD terminates prematurely (includes recent logs).
            TimeoutError: If the TCP port does not open before `timeout` seconds.
        """
        # Use a monotonic clock so system time adjustments cannot skew the deadline.
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            # 1. Fail-fast check: if OpenOCD already crashed (e.g., invalid `.cfg`,
            #    board unplugged, or FTDI USB busy with `openFPGALoader`), abort
            #    immediately and surface OpenOCD's own log tail to the LLM.
            if self._openocd_proc and self._openocd_proc.returncode is not None:
                tail = "\n".join(list(self._openocd_log)[-15:])
                raise RuntimeError(
                    f"OpenOCD exited early (rc={self._openocd_proc.returncode}).\n{tail}"
                )

            # 2. TCP readiness probe: try opening a lightweight connection to the
            #    GDB server port. Success proves OpenOCD finished JTAG init and is
            #    listening; close the probe socket immediately so GDB can connect.
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self._gdb_port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                # Port is not listening yet (`ConnectionRefusedError` is an OSError):
                # yield control to the asyncio event loop briefly and retry.
                await asyncio.sleep(0.1)

        # 3. OpenOCD stayed alive past the deadline without opening the GDB port
        #    (e.g., hung JTAG scan or port conflict); report the diagnostic log tail.
        tail = "\n".join(list(self._openocd_log)[-15:])
        raise TimeoutError(
            f"OpenOCD did not open GDB port {self._gdb_port} within {timeout}s.\n{tail}"
        )

    # ------------------------------------------------------------------
    # Inline GDB/MI transport (caller must hold self._op_lock)
    # ------------------------------------------------------------------
    # Why the caller MUST hold `self._op_lock`:
    #   1. All tools share one stdin/stdout pipe pair to a single GDB process.
    #   2. `asyncio.StreamReader` forbids concurrent `readline()` waiters on the
    #      same pipe (raising RuntimeError if two tool calls read simultaneously).
    #   3. Multi-step sequences (`_exec_and_wait_stop`, `step(count=N)`) must not
    #      be interleaved with other MI commands.
    #   4. `asyncio.Lock` is non-reentrant, so locking happens once at the public
    #      method boundary rather than inside these private helpers.

    async def _read_mi_record(self) -> dict[str, Any]:
        """Read one line from `gdb.stdout` and parse it into a pygdbmi record dict.

        This is the lowest-level framing helper and the ONLY place reading
        `gdb.stdout`. GDB/MI multiplexes several newline-delimited record types
        on stdout:
          - `<tok>^done|running|error,...` -> `type="result"` (command replies)
          - `*running` / `*stopped,...`    -> `type="notify"` (target state events)
          - `~"..."`, `=...`, `&"..."`     -> console/log/notify chatter
          - `(gdb)`                        -> prompt terminator (skipped)

        Raises:
            RuntimeError: If GDB closes stdout (EOF), indicating an unexpected exit.
        """
        _, _, stdout = self._require_gdb()
        while True:
            # Suspend without blocking the event loop until GDB emits a full line.
            raw = await stdout.readline()
            if not raw:
                # Empty bytes (b"") from readline() means EOF: the GDB process died.
                self._state = "disconnected"
                raise RuntimeError("GDB process terminated unexpectedly.")

            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            # Ignore blank lines and the MI prompt terminator `(gdb)`.
            if not line or line == "(gdb)":
                continue

            # Parse the raw MI text line into a structured dict via pygdbmi:
            # e.g. {'type': 'result', 'token': 4, 'message': 'done', 'payload': {...}}.
            parsed = parse_response(line)

            # Opportunistically track target state transitions even if an async
            # `*stopped`/`*running` arrives before the result record we are waiting for
            # (for instance, after an earlier `reset_target(halt=False)`).
            if parsed.get("type") == "notify":
                if parsed.get("message") == "stopped":
                    self._state = "halted"
                elif parsed.get("message") == "running":
                    self._state = "running"
            return parsed

    async def _send_mi(
        self,
        command: str,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute one synchronous GDB/MI command and return its result record.

        Wire protocol:
          - Writes `<token><command>\\n` to `gdb.stdin` (e.g., `4-break-insert main\\n`).
          - Reads records inline via `_read_mi_record()` until GDB echoes back
            `<token>^done,...`, `<token>^running`, or `<token>^error,...`.
          - Any intermediate console logs (`~`), notifications (`=`), or stale async
            records without our matching token are safely skipped.

        Raises:
            TimeoutError: If GDB does not reply within `timeout` seconds.
            RuntimeError: If GDB replies with `^error` (message surfaced to LLM).
        """
        _, stdin, _ = self._require_gdb()

        # Assign a unique monotonic correlation ID so we match only this command's reply.
        self._token += 1
        tok = self._token
        stdin.write(f"{tok}{command}\n".encode("utf-8"))
        # Flush Python's write buffer into the OS pipe so GDB receives the command immediately.
        await stdin.drain()

        async def _wait_result() -> dict[str, Any]:
            while True:
                parsed = await self._read_mi_record()
                if parsed.get("type") == "result" and parsed.get("token") == tok:
                    return parsed

        try:
            resp = await asyncio.wait_for(
                _wait_result(),
                timeout=timeout or self._default_timeout,
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Timed out waiting for GDB/MI response to '{command}'."
            ) from exc

        # Convert GDB-level errors (e.g. unknown symbol, bad memory access) into exceptions.
        if resp.get("message") == "error":
            payload = resp.get("payload")
            err_msg = (
                payload.get("msg", "Unknown GDB/MI error")
                if isinstance(payload, dict)
                else str(payload)
            )
            raise RuntimeError(f"GDB error on '{command}': {err_msg}")
        return resp

    async def _wait_for_stop(self, timeout: float) -> dict[str, Any]:
        """Wait inline for GDB's asynchronous `*stopped` notification.

        Used after starting target execution (`-exec-continue`, `-exec-step*`) or
        after sending `SIGINT` on timeout. Returns the `*stopped` payload dict
        containing fields like `reason`, `bkptno`, and `frame` (`addr`, `func`,
        `file`, `line`).
        """
        async def _loop() -> dict[str, Any]:
            while True:
                parsed = await self._read_mi_record()
                if parsed.get("type") == "notify" and parsed.get("message") == "stopped":
                    payload = parsed.get("payload")
                    return payload if isinstance(payload, dict) else {}

        return await asyncio.wait_for(_loop(), timeout=timeout)

    async def _exec_and_wait_stop(
        self,
        mi_command: str,
        *,
        timeout: float,
    ) -> StopResult:
        """Run a two-phase target execution command and return a structured StopResult.

        Execution commands in GDB/MI are split into two distinct wire events:
          Phase 1 (`_send_mi`): GDB immediately replies `<tok>^running` to confirm
            it resumed Ibex via OpenOCD.
          Phase 2 (`_wait_for_stop`): Once the core hits a breakpoint, completes a
            step, or traps, GDB emits `*stopped,...` asynchronously.

        Timeout recovery:
          If the target never stops within `timeout` seconds (e.g., firmware infinite
          loop or RTL bus stall), sends `SIGINT` to GDB. GDB translates `SIGINT` into
          an OpenOCD JTAG halt request (`haltreq`), giving us a second `*stopped`
          event with the exact PC where the CPU was stuck.
        """
        gdb_proc, _, _ = self._require_gdb()
        t0 = time.monotonic()
        timed_out = False

        # Phase 1: Start CPU execution and confirm GDB accepted the command (`^running`).
        await self._send_mi(mi_command, timeout=self._default_timeout)
        self._state = "running"

        # Phase 2: Wait for Ibex to halt (`*stopped`), falling back to SIGINT on timeout.
        try:
            payload = await self._wait_for_stop(timeout=timeout)
        except TimeoutError:
            timed_out = True
            # Request an immediate halt over JTAG so we can inspect where execution stalled.
            gdb_proc.send_signal(signal.SIGINT)
            try:
                payload = await self._wait_for_stop(timeout=3.0)
            except TimeoutError:
                # Target ignored even the JTAG halt (likely clock/reset/RTL lockup).
                self._state = "error"
                return StopResult(
                    state="error",
                    reason="timeout_unresponsive_target",
                    pc=None,
                    timed_out=True,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                )

        # Map GDB's `*stopped` payload fields into our typed Pydantic StopResult DTO.
        frame = payload.get("frame") if isinstance(payload.get("frame"), dict) else {}
        bkpt_raw = payload.get("bkptno")
        line_raw = frame.get("line")

        return StopResult(
            state=self._state,
            reason="timeout" if timed_out else str(payload.get("reason") or "stopped"),
            pc=frame.get("addr"),
            function=frame.get("func"),
            file=frame.get("file"),
            line=int(line_raw) if isinstance(line_raw, str) and line_raw.isdigit() else None,
            breakpoint_id=int(bkpt_raw) if isinstance(bkpt_raw, str) and bkpt_raw.isdigit() else None,
            timed_out=timed_out,
            elapsed_seconds=round(time.monotonic() - t0, 3),
        )

    async def _read_pc_locked(self) -> str | None:
        """Read the current `$pc` hex address via MI expression evaluation.

        Preferred over parsing a stack frame because it works even when Ibex is
        halted in raw boot ROM or unmapped code without DWARF debug symbols.
        Returns `None` instead of raising so callers (`start_session`, `reset_target`)
        still succeed if `$pc` cannot be evaluated.
        """
        try:
            resp = await self._send_mi('-data-evaluate-expression "$pc"', timeout=5.0)
            payload = resp.get("payload")
            if isinstance(payload, dict) and payload.get("value"):
                # GDB may format `$pc` as '0x00001040 <main>'; keep only the hex address.
                return str(payload["value"]).split()[0]
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # DebugAdapter protocol implementation (10 operations)
    # ------------------------------------------------------------------
    # Every public method below acquires `self._op_lock` at entry so concurrent
    # MCP tool calls execute strictly one at a time over the shared GDB pipes.

    async def start_session(
        self,
        elf_rel_path: str,
        openocd_cfg_rel_path: str,
        load_elf: bool = True,
        reset_halt: bool = True,
    ) -> DebugSessionInfo:
        """Launch OpenOCD + RISC-V GDB, attach to Ibex over JTAG, and optionally load the ELF.

        Bootstrap sequence:
          1. Validate `.elf` and `.cfg` paths under `HOST_WORKSPACE_ROOT` (fail-fast).
          2. Tear down any active session so the FTDI USB JTAG interface is free.
          3. Spawn OpenOCD (GDB RSP port only) and wait until its TCP port listens.
          4. Spawn `riscv64-elf-gdb --interpreter=mi3`, load DWARF symbols locally,
             and connect to OpenOCD via `extended-remote`.
          5. Optionally issue `monitor reset halt` and `-target-download` (writes
             firmware sections into SoC RAM over JTAG.

        Any failure mid-startup triggers `_cleanup_locked()` rollback so OpenOCD
        never stays orphaned holding the USB probe.
        """
        async with self._op_lock:
            if not self._workspace_root:
                raise RuntimeError(
                    "HOST_WORKSPACE_ROOT must be configured for local debugging."
                )

            # Resolve workspace-relative paths to absolute host paths and verify
            # both files exist before claiming the USB JTAG probe.
            elf_abs = (self._workspace_root / elf_rel_path).resolve()
            cfg_abs = (self._workspace_root / openocd_cfg_rel_path).resolve()
            if not elf_abs.is_file() or not cfg_abs.is_file():
                raise FileNotFoundError(
                    f"Missing ELF or OpenOCD cfg: '{elf_abs}', '{cfg_abs}'"
                )

            # Replace any lingering session so OpenOCD can open the FTDI probe cleanly.
            if self._openocd_proc or self._gdb_proc:
                await self._cleanup_locked()

            self._openocd_log.clear()

            try:
                # 1. Start OpenOCD exposing ONLY the GDB RSP TCP port (disable unused
                #    Tcl/Telnet servers). Port directives MUST precede `-f` because
                #    some board `.cfg` scripts invoke `init` immediately.
                openocd_cmd = [
                    self._openocd_bin,
                    "-c", f"gdb_port {self._gdb_port}",
                    "-c", "tcl_port disabled",
                    "-c", "telnet_port disabled",
                    "-f", str(cfg_abs),
                ]
                self._openocd_proc = await asyncio.create_subprocess_exec(
                    *openocd_cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                assert self._openocd_proc.stdout is not None
                # Start draining OpenOCD logs immediately so its OS pipe never stalls.
                self._openocd_reader_task = asyncio.create_task(
                    self._openocd_reader_loop(self._openocd_proc.stdout)
                )
                # Wait until JTAG init finishes and localhost:<gdb_port> accepts TCP.
                await self._wait_for_openocd_port(timeout=6.0)

                # 2. Start RISC-V GDB in Machine Interface v3 mode:
                #    `-nx` ignores user `.gdbinit` files; `-q` suppresses banner noise.
                self._gdb_proc = await asyncio.create_subprocess_exec(
                    self._gdb_bin, "--interpreter=mi3", "-nx", "-q",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )

                # 3. Load ELF symbols into GDB on the host (for symbol/line lookup),
                #    then attach GDB to OpenOCD's RSP server.
                await self._send_mi(f'-file-exec-and-symbols "{elf_abs.as_posix()}"')
                await self._send_mi(f"-target-select extended-remote 127.0.0.1:{self._gdb_port}")

                if reset_halt:
                    # Assert SoC reset with `haltreq` so Ibex stops at its reset vector.
                    await self._send_mi('-interpreter-exec console "monitor reset halt"')
                    self._state = "halted"

                if load_elf:
                    # Program ELF loadable sections (.text/.data) into SoC RAM over JTAG.
                    await self._send_mi("-target-download", timeout=30.0)
                    self._state = "halted"

                pc = await self._read_pc_locked()

                return DebugSessionInfo(
                    active=True,
                    state=self._state,
                    elf_path=elf_rel_path,
                    openocd_cfg=openocd_cfg_rel_path,
                    gdb_port=self._gdb_port,
                    pc=pc,
                    loaded_elf=load_elf,
                    openocd_log_tail=list(self._openocd_log)[-15:],
                )
            except Exception:
                # Defensive rollback: tear down partial processes and free FTDI USB.
                await self._cleanup_locked()
                raise

    async def stop_session(self) -> DebugSessionInfo:
        """Gracefully terminate GDB and OpenOCD and release the FPGA JTAG interface.

        Must be called before reflashing the FPGA bitstream with `openFPGALoader`,
        since OpenOCD holds exclusive access to the Nexys A7 FTDI USB channel.
        """
        async with self._op_lock:
            # Capture diagnostic log tail before cleanup resets the session.
            log_tail = list(self._openocd_log)[-10:]
            await self._cleanup_locked()
            return DebugSessionInfo(
                active=False,
                state="disconnected",
                elf_path=None,
                openocd_cfg=None,
                gdb_port=self._gdb_port,
                pc=None,
                loaded_elf=False,
                openocd_log_tail=log_tail,
            )

    async def set_breakpoint(
        self,
        location: str,
        hardware: bool = False,
        temporary: bool = False,
    ) -> BreakpointInfo:
        """Insert a software or hardware breakpoint at a symbol, file:line, or `*addr`.

        On Ibex:
          - Software breakpoints (`hardware=False`) patch RAM instructions with
            `ebreak`/`c.ebreak` (unlimited in RAM, unusable in ROM).
          - Hardware breakpoints (`hardware=True`, `-h`) use the Ibex Debug Trigger
            Module comparators (scarce slots, but work in ROM and leave RAM untouched).
          - Temporary breakpoints (`temporary=True`, `-t`) auto-delete after first hit.
        """
        async with self._op_lock:
            flags = [f for f, enabled in (("-h", hardware), ("-t", temporary)) if enabled]
            flag_str = f"{' '.join(flags)} " if flags else ""
            resp = await self._send_mi(f"-break-insert {flag_str}{location}")

            # Extract structured breakpoint metadata returned by GDB/MI.
            bkpt = (resp.get("payload") or {}).get("bkpt", {})
            line_raw = bkpt.get("line")

            return BreakpointInfo(
                breakpoint_id=int(bkpt["number"]),
                location=location,
                address=bkpt.get("addr"),
                function=bkpt.get("func"),
                file=bkpt.get("file"),
                line=int(line_raw) if isinstance(line_raw, str) and line_raw.isdigit() else None,
                # GDB may automatically promote a breakpoint to HW (e.g., in ROM).
                hardware=hardware or ("hw" in str(bkpt.get("type", ""))),
                temporary=temporary,
                enabled=bkpt.get("enabled", "y") == "y",
            )

    async def remove_breakpoint(self, breakpoint_id: int) -> BreakpointRemovalResult:
        """Delete a breakpoint by its GDB numeric ID.

        Frees scarce Ibex hardware trigger slots or restores the original RAM
        instruction replaced by a software `ebreak`.
        """
        async with self._op_lock:
            await self._send_mi(f"-break-delete {breakpoint_id}")
            return BreakpointRemovalResult(breakpoint_id=breakpoint_id, removed=True)

    async def continue_execution(self, timeout_seconds: float) -> StopResult:
        """Resume Ibex execution at full FPGA clock speed until halt or timeout.

        If no breakpoint or trap is hit within `timeout_seconds` (e.g., infinite
        firmware loop or RTL bus lockup), `_exec_and_wait_stop` sends `SIGINT` to
        force a JTAG halt and report where the PC was stuck.
        """
        async with self._op_lock:
            return await self._exec_and_wait_stop("-exec-continue", timeout=timeout_seconds)

    async def step(self, mode: StepMode, count: int) -> StopResult:
        """Step target execution by `count` instructions or source lines.

        Modes:
          - `instruction` (`-exec-step-instruction` / `stepi`): executes 1 RV32
            machine instruction using Ibex's `dcsr.step` single-step hardware bit.
          - `step` (`-exec-step`): steps 1 C source line, entering function calls.
          - `next` (`-exec-next`): steps 1 C source line, stepping over calls.
        """
        cmd_map: dict[StepMode, str] = {
            "instruction": "-exec-step-instruction",
            "step": "-exec-step",
            "next": "-exec-next",
        }
        mi_cmd = cmd_map[mode]
        async with self._op_lock:
            result: StopResult | None = None
            for _ in range(count):
                result = await self._exec_and_wait_stop(mi_cmd, timeout=self._default_timeout)
                # Stop early if we hit a breakpoint, trap, signal, or timeout instead
                # of normal `end-stepping-range` completion.
                if result.timed_out or result.reason != "end-stepping-range":
                    break
            assert result is not None
            return result

    async def reset_target(self, halt: bool = True) -> StopResult:
        """Reset the Ibex core via OpenOCD JTAG without restarting the debug session.

        `halt=True` (`monitor reset halt`) stops Ibex at its reset vector before
        executing the first instruction, allowing deterministic bug reproduction.
        `halt=False` (`monitor reset run`) lets the core boot and run freely.
        """
        async with self._op_lock:
            t0 = time.monotonic()
            if halt:
                await self._send_mi('-interpreter-exec console "monitor reset halt"')
                self._state = "halted"
                pc = await self._read_pc_locked()
                return StopResult(
                    state="halted",
                    reason="reset-halt",
                    pc=pc,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                )
            await self._send_mi('-interpreter-exec console "monitor reset run"')
            self._state = "running"
            return StopResult(
                state="running",
                reason="reset-run",
                pc=None,
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )

    async def read_registers(
        self,
        include_csrs: bool = True,
        names: list[str] | None = None,
    ) -> RegisterDump:
        """Read RV32I GPRs and diagnostic Ibex CSRs (or an explicit register subset).

        Why this takes 4 steps:
          GDB/MI `-data-list-register-values` does NOT accept register names
          (like "a0" or "mcause")—it only accepts GDB's internal numeric indices
          (like 10 or 834), and CSR indices depend on OpenOCD's XML target
          description. So we do a round-trip:
            Requested names -> GDB indices -> Read values -> Map indices back to names.

        `-data-list-register-names` is served from GDB's local RAM (zero JTAG
        traffic), so querying it on the fly avoids keeping a cache in `self`.
        """
        async with self._op_lock:
            # ------------------------------------------------------------------
            # 1. Fetch GDB's ordered register name table (index == GDB number)
            # ------------------------------------------------------------------
            # Raw GDB/MI response:
            #   5^done,register-names=["zero","ra",...,"a0",...,"pc","","mcause"]
            # Parsed by pygdbmi into `names_resp`:
            #   {
            #       "type": "result", "token": 5, "message": "done",
            #       "payload": {
            #           "register-names": [
            #               "zero",    # index 0
            #               "ra",      # index 1
            #               ...,
            #               "pc",      # index 32
            #               "",        # index 33 (empty slot: unimplemented FPU/CSR)
            #               "mcause",  # index 834 (example)
            #           ]
            #       }
            #   }
            names_resp = await self._send_mi("-data-list-register-names", timeout=5.0)

            # Extract the raw list safely (`or {}` handles both missing key and "payload": None).
            payload = names_resp.get("payload") or {}
            raw_names = payload.get("register-names", [])

            # Build both lookups in one pass:
            #   - `reg_names[index]`  -> name (keeps "" slots so list indices stay aligned with GDB)
            #   - `name_to_num[name]` -> GDB numeric index (only valid, non-empty names)
            reg_names: list[str] = []
            name_to_num: dict[str, int] = {}

            for index, item in enumerate(raw_names):
                if isinstance(item, str) and item != "":
                    reg_names.append(item)
                    name_to_num[item] = index
                else:
                    reg_names.append("")

            # ------------------------------------------------------------------
            # 2. Translate requested register names into unique GDB indices
            # ------------------------------------------------------------------
            # Use the explicit `names` list if provided; otherwise default to all
            # RV32I GPRs plus the key Ibex diagnostic CSRs (when `include_csrs=True`).
            requested = (
                names
                if names is not None
                else list(self._GPR_NAMES) + (list(self._IBEX_CSR_NAMES) if include_csrs else [])
            )

            missing: list[str] = []
            target_nums: list[int] = []
            for name in requested:
                num = name_to_num.get(name)
                if num is None:
                    # Only record unknown names when the caller asked for them explicitly:
                    # `_GPR_NAMES` intentionally lists both 'fp' and 's0' aliases for x8,
                    # and GDB exposes only one of the two, so reporting misses on the
                    # default set would produce a false-positive warning on every call.
                    if names is not None:
                        missing.append(name)
                elif num not in target_nums:
                    # Deduplicate so repeated names (e.g., ["a0", "a0"]) are read once.
                    target_nums.append(num)

            # Critical guard: sending `-data-list-register-values x ` with NO indices
            # tells GDB to dump *every* register in the XML description (hundreds/thousands
            # of CSRs over JTAG). Return early if none of the requested names matched.
            if not target_nums:
                return RegisterDump(pc=None, gpr={}, csr={}, missing_names=missing)

            # ------------------------------------------------------------------
            # 3. Read ONLY the selected indices in hex (`x`) in one JTAG call
            # ------------------------------------------------------------------
            # Turns [32, 10, 834] into "32 10 834" -> `-data-list-register-values x 32 10 834`.
            # Raw GDB/MI response:
            #   6^done,register-values=[{number="32",value="0x1040"},{number="10",value="0x2a"},...]
            # Parsed by pygdbmi into `resp["payload"]["register-values"]`:
            #   [
            #       {"number": "32",  "value": "0x1040"},  # Note: "number" is a string,
            #       {"number": "10",  "value": "0x2a"},    # and GDB omits the register name.
            #       {"number": "834", "value": "0x2"},
            #   ]
            num_args = " ".join(str(n) for n in target_nums)
            resp = await self._send_mi(f"-data-list-register-values x {num_args}")
            entries = (resp.get("payload") or {}).get("register-values", [])

            # ------------------------------------------------------------------
            # 4. Map numeric indices back to names and split into pc / gpr / csr
            # ------------------------------------------------------------------
            gpr_set = set(self._GPR_NAMES)
            gpr: dict[str, str] = {}
            csr: dict[str, str] = {}
            pc_val: str | None = None

            for entry in entries:
                # Convert GDB's string index ("32") to int and look up its name ("pc").
                reg_num = int(entry["number"])
                reg_name = reg_names[reg_num] if reg_num < len(reg_names) else f"r{reg_num}"
                reg_val = str(entry["value"])

                # Place `pc` in both the top-level shortcut field and `gpr`,
                # standard RV32I registers in `gpr`, and everything else (e.g. mcause,
                # mepc, dcsr) in `csr`.
                if reg_name == "pc":
                    pc_val = reg_val
                    gpr[reg_name] = reg_val
                elif reg_name in gpr_set:
                    gpr[reg_name] = reg_val
                else:
                    csr[reg_name] = reg_val

            return RegisterDump(pc=pc_val, gpr=gpr, csr=csr, missing_names=missing)

    async def read_memory(
        self,
        address: int,
        length_bytes: int,
        word_size: int = 4,
    ) -> MemoryReadResult:
        """Read raw bytes from target SRAM or MMIO peripheral space over JTAG.

        Returns both:
          - `raw_hex`: contiguous hex byte stream in ascending address order
            (useful for ASCII strings or raw byte buffers).
          - `words`: bytes grouped into little-endian integer words of
            `word_size` bytes (1, 2, or 4), matching RV32/Ibex endianness so
            the LLM can read 32-bit pointers, stack values, and MMIO registers
            directly without mentally reversing byte order.
        """
        async with self._op_lock:
            # ------------------------------------------------------------------
            # 1. Request raw memory bytes from GDB/MI
            # ------------------------------------------------------------------
            # Format `address` as 8 zero-padded lowercase hex digits (32-bit RV32):
            # e.g., address=0x100000, length_bytes=8 -> `-data-read-memory-bytes 0x00100000 8`.
            #
            # Raw GDB/MI response:
            #   8^done,memory=[{begin="0x00100000",offset="0x00000000",
            #                   end="0x00100008",contents="78563412efbeadde"}]
            # Parsed by pygdbmi into `resp`:
            #   {
            #       "type": "result", "token": 8, "message": "done",
            #       "payload": {
            #           "memory": [
            #               {
            #                   "begin": "0x00100000",
            #                   "offset": "0x00000000",
            #                   "end": "0x00100008",
            #                   "contents": "78563412efbeadde",
            #               }
            #           ]
            #       }
            #   }
            resp = await self._send_mi(
                f"-data-read-memory-bytes 0x{address:08x} {length_bytes}"
            )

            # ------------------------------------------------------------------
            # 2. Concatenate memory blocks into raw bytes
            # ------------------------------------------------------------------
            # GDB/MI returns a list of blocks (usually 1 for contiguous SRAM, but
            # may split across regions). Stitch all `"contents"` hex strings together.
            payload = resp.get("payload") or {}
            mem_blocks = payload.get("memory", [])

            hex_parts: list[str] = []
            for block in mem_blocks:
                hex_parts.append(str(block.get("contents", "")))
            raw_hex = "".join(hex_parts)

            # Convert ASCII hex pairs into actual bytes:
            # "78563412efbeadde" (16 chars) -> b"\x78\x56\x34\x12\xef\xbe\xad\xde" (8 bytes).
            raw_bytes = bytes.fromhex(raw_hex) if raw_hex else b""

            # ------------------------------------------------------------------
            # 3. Group bytes into RV32 little-endian words
            # ------------------------------------------------------------------
            # On little-endian RV32 (Ibex), the least-significant byte lives at
            # the lowest address: bytes [0x78, 0x56, 0x34, 0x12] represent 0x12345678.
            #
            # `aligned_len` drops any incomplete trailing bytes (e.g., if 6 bytes
            # were read with word_size=4, aligned_len=4 so we decode only the full
            # first word instead of zero-padding a fake second word; trailing bytes
            # remain intact in `raw_hex`).
            words: list[str] = []
            aligned_len = len(raw_bytes) - (len(raw_bytes) % word_size)
            hex_digits = word_size * 2  # 1 byte = 2 hex digits (e.g., 4 bytes -> 8 digits)

            for offset in range(0, aligned_len, word_size):
                chunk = raw_bytes[offset : offset + word_size]
                # conversion from little endian format such that the LLM does not have to 
                # make the conversion on its own which often is source of errors.
                val = int.from_bytes(chunk, byteorder="little")
                # Format with leading zeros to match word width:
                # word_size=1 -> 0x0a, word_size=2 -> 0x00ff, word_size=4 -> 0x12345678.
                words.append(f"0x{val:0{hex_digits}x}")

            return MemoryReadResult(
                address=f"0x{address:08x}",
                length_bytes=len(raw_bytes),
                word_size=word_size,
                raw_hex=raw_hex,
                words=words,
            )

    async def disassemble(
        self,
        address: int | None = None,
        instruction_count: int = 10,
    ) -> DisasmResult:
        """Disassemble `instruction_count` RV32/RV32C instructions from `address` or `$pc`.

        GDB itself decodes the machine instructions (we do not disassemble in Python).
        Using MI mode `-- 2` returns BOTH the decoded assembly text and the raw
        machine bytes (`opcodes`), which helps spot memory corruption, misaligned
        jumps, or unexpected 2-byte RV32C vs 4-byte RV32I encodings.
        """
        async with self._op_lock:
            # ------------------------------------------------------------------
            # 1. Resolve start address (explicit address or current target `$pc`)
            # ------------------------------------------------------------------
            if address is None:
                pc_str = await self._read_pc_locked()
                if not pc_str:
                    raise RuntimeError("Unable to read current PC for disassembly.")
                # Convert hex string (e.g., "0x00001040") to integer for arithmetic.
                start_addr = int(pc_str, 16)
            else:
                start_addr = address

            # ------------------------------------------------------------------
            # 2. Request disassembly + raw opcodes from GDB/MI
            # ------------------------------------------------------------------
            # `-data-disassemble` takes a byte range (`-s start -e end`), not an
            # instruction count. Since max RV32 instruction width is 4 bytes (2 bytes
            # for compressed RV32C), spanning `instruction_count * 4` bytes ensures
            # GDB decodes at least `instruction_count` instructions; we slice below.
            end_addr = start_addr + (instruction_count * 4)

            # Mode `-- 2` requests assembly mnemonics + raw hex opcode bytes.
            #
            # Raw GDB/MI response:
            #   9^done,asm_insns=[
            #       {address="0x00001040",func-name="main",offset="0",
            #        opcodes="13 01 01 ff",inst="addi\tsp,sp,-16"},
            #       {address="0x00001044",func-name="main",offset="4",
            #        opcodes="23 26 11 00",inst="sw\tra,12(sp)"},
            #       {address="0x00001048",func-name="main",offset="8",
            #        opcodes="82 80",inst="ret"}
            #   ]
            # Parsed by pygdbmi into `resp`:
            #   {
            #       "type": "result", "token": 9, "message": "done",
            #       "payload": {
            #           "asm_insns": [
            #               {
            #                   "address":   "0x00001040",
            #                   "func-name": "main",            # omitted if no symbols
            #                   "offset":    "0",               # string; omitted if no symbols
            #                   "opcodes":   "13 01 01 ff",     # LE bytes for 0xff010113
            #                   "inst":      "addi\tsp,sp,-16", # decoded assembly
            #               },
            #               ...
            #           ]
            #       }
            #   }
            resp = await self._send_mi(
                f"-data-disassemble -s 0x{start_addr:08x} -e 0x{end_addr:08x} -- 2"
            )

            # Extract the instruction list safely (`or {}` handles `"payload": None`).
            payload = resp.get("payload") or {}
            raw_insns = payload.get("asm_insns", [])

            # ------------------------------------------------------------------
            # 3. Map each GDB dict into a typed `DisasmInstruction` DTO
            # ------------------------------------------------------------------
            # Slice to `[:instruction_count]` in case 2-byte RV32C instructions
            # caused more than `instruction_count` items to fit in the byte range.
            instructions: list[DisasmInstruction] = []
            for item in raw_insns[:instruction_count]:
                # GDB sends `offset` as a decimal string (e.g., "4") or omits it
                # completely when disassembling raw/symbol-less addresses (e.g., Boot ROM).
                off_raw = item.get("offset")
                if isinstance(off_raw, str) and off_raw.isdigit():
                    offset_val: int | None = int(off_raw)
                else:
                    offset_val = None

                instructions.append(
                    DisasmInstruction(
                        address=str(item.get("address", "")),
                        opcodes=item.get("opcodes"),
                        instruction=str(item.get("inst", "")),
                        function=item.get("func-name"),
                        offset=offset_val,
                    )
                )

            return DisasmResult(
                start_address=f"0x{start_addr:08x}",
                instructions=instructions,
            )