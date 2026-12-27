"""Docker-based infrastructure adapter for executing Vivado workflow jobs.

Implements the VivadoAdapter protocol by running non-blocking Vivado batch
processes inside a Linux container (hosted on OrbStack) via asynchronous
`docker exec` subprocesses.

Job state is persisted entirely on the container filesystem under
`<container_home>/.mcp_jobs/<job_id>/` rather than in server RAM, keeping the
MCP server stateless across polling calls and resilient to client restarts.
"""

import asyncio
import json
from pathlib import PurePosixPath
import re
import shlex
import time
from typing import Any
import uuid

from fpga_mcp.schemas.models import VivadoArtifacts, VivadoJob, VivadoStage


class DockerVivadoAdapter:
    """Executes and monitors Vivado synthesis, implementation, bitstream, and full jobs.

    Each job owns an isolated working directory at
    `<container_home>/.mcp_jobs/<job_id>/` containing:
      - `meta.json`: Immutable job parameters and host start timestamp.
      - `run.sh`: Generated bash wrapper that sources Vivado and runs Tcl script(s).
      - `pid`: PID of the running `run.sh` process inside the container.
      - `vivado.log`: Combined stdout/stderr output from Vivado.
      - `artifacts.env`: Key-value outputs written by Tcl scripts (paths, WNS, top module).
      - `finished_at`: Unix epoch timestamp recorded at completion.
      - `exit_code`: Final return code, atomically moved into place on exit.
    """
    
    # Strict regex allowlist for job_id (1 to 32 alphanumeric chars, '_' or '-').
    # Because job_id comes from the LLM and is interpolated into a container path
    # (`.mcp_jobs/<job_id>`), this prevents path traversal (e.g. '../') and shell injection.
    _JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
    
    # Sentinel marker printed between different shell outputs in `get_job_status`.
    # Allows fetching 6 separate pieces of state (meta, exit_code, finished_at, pid,
    # artifacts, log) in ONE `docker exec` call instead of 6, then splitting them safely.
    _FIELD_SEP = "__MCP_FIELD_SEP__"

    def __init__(
        self,
        container_name: str,
        container_user: str,
        container_home: str,
        settings_script: str,
        synth_tcl_script: str,
        impl_tcl_script: str,
        bitstream_tcl_script: str,
    ) -> None:
        self._container = container_name
        self._user = container_user
        self._home = PurePosixPath(container_home)
        self._settings = settings_script
        self._synth_tcl = synth_tcl_script
        self._impl_tcl = impl_tcl_script
        self._bitstream_tcl = bitstream_tcl_script

    async def _run_docker(
        self,
        cmd: list[str],
        *,
        detach: bool = False,
    ) -> tuple[int, str]:
        """Run a command inside the target container via `docker exec`."""
        docker_cmd = ["docker", "exec"]
        if detach:
            docker_cmd.append("-d")
        if self._user:
            docker_cmd.extend(["-u", self._user])
        docker_cmd.append(self._container)
        docker_cmd.extend(cmd)

        proc = await asyncio.create_subprocess_exec(
            *docker_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Asynchronously drain both stdout and stderr pipes until EOF and wait for
        # `docker exec` to exit. Using `communicate()` avoids OS pipe-buffer deadlocks
        # that can happen when reading piped stdout/stderr manually. Returns raw bytes.
        stdout_b, stderr_b = await proc.communicate()
        # Extract the exit status
        rc = proc.returncode or 0
        # Decode raw bytes into UTF-8 strings.
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        return rc, stdout if rc == 0 else (stderr or stdout)

    def _to_rel_path(self, container_path: str | None) -> str | None:
        """Convert an absolute container path under container_home to a relative POSIX path."""
        if not container_path or container_path == "NONE":
            return None
        try:
            return PurePosixPath(container_path).relative_to(self._home).as_posix()
        except ValueError:
            return container_path

    def _parse_artifacts(self, raw: str) -> VivadoArtifacts | None:
        """Convert raw `KEY=VALUE` text from `artifacts.env` into a typed VivadoArtifacts DTO.

        The Tcl scripts append build outputs (resolved top module, checkpoint/report/bitstream
        paths, loaded XDC files, and timing WNS) to `$JOB_DIR/artifacts.env`. This method parses
        that plain-text file, normalizes container paths to relative paths under `/home/user`,
        coerces numeric/boolean timing fields, and returns `None` if no artifacts exist yet.
        """
        # Bash prints "NONE" (or empty output) when `artifacts.env` hasn't been written yet
        # (e.g., while Stage 1 is still running).
        stripped = raw.strip()
        if not stripped or stripped == "NONE":
            return None

        # Parse every `KEY=VALUE` line into a dictionary.
        # Note: In chained `full` runs, all 3 Tcl scripts append to the same file, so
        # later writes naturally overwrite repeated keys (e.g., STAGE_COMPLETED progresses
        # "synth" -> "impl" -> "bitstream") while distinct artifact paths accumulate.
        kv: dict[str, str] = {}
        for line in stripped.splitlines():
            if "=" not in line:
                continue  # Ignore blank or malformed lines defensively.
            # Split only on the first '=' so values containing '=' remain intact.
            key, val = line.split("=", 1)
            kv[key.strip()] = val.strip()

        if not kv:
            return None

        # `XDC_FILES` is serialized by Tcl as a comma-separated list of absolute paths (or "NONE").
        # Split it back into a list and strip `/home/user/` from each path.
        xdc_raw = kv.get("XDC_FILES", "")
        xdc_files: list[str] = []
        if xdc_raw and xdc_raw != "NONE":
            for item in xdc_raw.split(","):
                rel = self._to_rel_path(item.strip())
                if rel:
                    xdc_files.append(rel)

        # Parse Worst Negative Slack (WNS in nanoseconds). Combinational or unconstrained
        # designs have no timing paths, so Tcl writes "N/A". A non-negative WNS (>= 0.0 ns)
        # means setup timing constraints were met.
        wns_ns: float | None = None
        timing_met: bool | None = None
        wns_raw = kv.get("WNS_NS", "")
        if wns_raw and wns_raw != "N/A":
            try:
                wns_ns = round(float(wns_raw), 4)
                timing_met = wns_ns >= 0.0
            except ValueError:
                wns_ns = None

        # Validate `STAGE_COMPLETED` against the Pydantic Literal allowlist so unexpected
        # text in `artifacts.env` cannot trigger a Pydantic ValidationError.
        stage_completed = kv.get("STAGE_COMPLETED")
        if stage_completed not in ("synth", "impl", "bitstream"):
            stage_completed = None

        # Assemble the final Pydantic model, converting all absolute container file paths
        # to relative paths so the LLM can pass them directly into the next MCP tool.
        return VivadoArtifacts(
            resolved_top_module=kv.get("TOP_MODULE") or None,
            stage_completed=stage_completed,
            xdc_files=xdc_files,
            synth_dcp=self._to_rel_path(kv.get("SYNTH_DCP")),
            synth_util_rpt=self._to_rel_path(kv.get("SYNTH_UTIL_RPT")),
            routed_dcp=self._to_rel_path(kv.get("ROUTED_DCP")),
            impl_util_rpt=self._to_rel_path(kv.get("IMPL_UTIL_RPT")),
            timing_rpt=self._to_rel_path(kv.get("TIMING_RPT")),
            drc_rpt=self._to_rel_path(kv.get("DRC_RPT")),
            wns_ns=wns_ns,
            timing_met=timing_met,
            bitstream_path=self._to_rel_path(kv.get("BITSTREAM_PATH")),
        )

    async def _launch_job(
        self,
        *,
        stage: VivadoStage,
        input_path: str,
        top_module: str | None,
        xdc_path: str | None,
        part: str | None,
        pipeline_cmd: str,
    ) -> VivadoJob:
        """Create `.mcp_jobs/<job_id>`, write `meta.json` + `run.sh`, and launch detached.

        Shared job-spawning engine used by all four workflow methods (`start_synthesis`,
        `start_implementation`, `start_bitstream`, and `start_full_flow`). Each caller
        supplies only its Vivado shell command (`pipeline_cmd`) and metadata; this method
        handles isolated directory setup, container-side logging, atomic exit-code
        tracking, and non-blocking detached execution.

        Note: The `*` enforces keyword-only arguments to prevent accidental positional
        swaps among multiple string parameters.
        """
        # Short random ID for the job folder; host timestamp is used later to compute elapsed time.
        job_id = uuid.uuid4().hex[:8]
        started_at = time.time()
        job_dir = (self._home / ".mcp_jobs" / job_id).as_posix()

        # Persist immutable job metadata so `get_job_status` can reconstruct the VivadoJob
        # statelessly from disk even after an MCP server restart.
        meta: dict[str, Any] = {
            "job_id": job_id,
            "stage": stage,
            "input_path": input_path,
            "top_module": top_module,
            "xdc_path": xdc_path,
            "part": part,
            "started_at": started_at,
        }
        meta_json = json.dumps(meta)

        # Build the container-side wrapper script (`run.sh`):
        # - `ARTIFACTS_FILE` is referenced by `pipeline_cmd` and passed to each Tcl script.
        # - `echo $$` records the wrapper's PID so polling can check liveness via `kill -0`.
        # - `{ ... } > vivado.log 2>&1` groups `source settings64.sh` and `pipeline_cmd`
        #   so both environment errors and Vivado output stream to the same container file.
        # - `RC=$?` captures the final exit code before running any cleanup/timestamp commands.
        # - Writing `exit_code.tmp` + `mv` performs an atomic POSIX rename so concurrent
        #   polling never observes a half-written `exit_code` file.
        run_script = (
            "#!/usr/bin/env bash\n"
            f"JOB_DIR={shlex.quote(job_dir)}\n"
            'ARTIFACTS_FILE="$JOB_DIR/artifacts.env"\n'
            'echo $$ > "$JOB_DIR/pid"\n'
            "{\n"
            f"  source {shlex.quote(self._settings)} && \\\n"
            f"  {pipeline_cmd}\n"
            '} > "$JOB_DIR/vivado.log" 2>&1\n'
            "RC=$?\n"
            'date +%s > "$JOB_DIR/finished_at"\n'
            'printf "%d\\n" "$RC" > "$JOB_DIR/exit_code.tmp"\n'
            'mv "$JOB_DIR/exit_code.tmp" "$JOB_DIR/exit_code"\n'
        )

        # Step 1 (synchronous): create the job directory and materialize `meta.json` and
        # executable `run.sh`. Every interpolated payload is shell-escaped with `shlex.quote`.
        setup_cmd = (
            f"mkdir -p {shlex.quote(job_dir)} && "
            f"printf '%s' {shlex.quote(meta_json)} > {shlex.quote(job_dir + '/meta.json')} && "
            f"printf '%s' {shlex.quote(run_script)} > {shlex.quote(job_dir + '/run.sh')} && "
            f"chmod +x {shlex.quote(job_dir + '/run.sh')}"
        )

        rc, out = await self._run_docker(["bash", "-lc", setup_cmd])
        if rc != 0:
            raise RuntimeError(
                f"Failed to prepare job directory inside container: {out.strip()}"
            )

        # Step 2 (detached): spawn `run.sh` via `docker exec -d` and return immediately.
        # Once started, Vivado runs independently of the MCP server process lifecycle.
        rc, out = await self._run_docker(["bash", f"{job_dir}/run.sh"], detach=True)
        if rc != 0:
            raise RuntimeError(
                f"Failed to launch Vivado in background: {out.strip()}"
            )

        # Return the initial DTO immediately so the LLM gets `job_id` without waiting for Vivado.
        return VivadoJob(
            job_id=job_id,
            stage=stage,
            status="running",
            input_path=input_path,
            top_module=top_module,
            xdc_path=xdc_path,
            part=part,
            elapsed_seconds=0.0,
            exit_code=None,
            artifacts=None,
            log_tail=[],
        )

    def _resolve_xdc_container_arg(self, xdc_rel_path: str) -> str:
        """Translate the validated XDC parameter into the exact CLI argument expected by Tcl."""
        if xdc_rel_path in ("auto", "none"):
            return xdc_rel_path
        return (self._home / xdc_rel_path).as_posix()

    async def start_synthesis(
        self,
        rtl_rel_dir: str,
        top_module: str,
        part: str,
    ) -> VivadoJob:
        """Launch Stage 1: RTL synthesis producing a `.dcp` checkpoint and utilization report."""
        rtl_container_dir = (self._home / rtl_rel_dir).as_posix()
        pipeline_cmd = (
            "vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._synth_tcl)} \\\n"
            f"    -tclargs {shlex.quote(rtl_container_dir)} "
            f"{shlex.quote(top_module)} {shlex.quote(part)} \"$ARTIFACTS_FILE\""
        )
        return await self._launch_job(
            stage="synth",
            input_path=rtl_rel_dir,
            top_module=top_module,
            xdc_path=None,
            part=part,
            pipeline_cmd=pipeline_cmd,
        )

    async def start_implementation(
        self,
        dcp_rel_path: str,
        xdc_rel_path: str,
    ) -> VivadoJob:
        """Launch Stage 2: Place & Route from a post-synthesis `.dcp` checkpoint."""
        dcp_container_path = (self._home / dcp_rel_path).as_posix()
        xdc_container_arg = self._resolve_xdc_container_arg(xdc_rel_path)
        pipeline_cmd = (
            "vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._impl_tcl)} \\\n"
            f"    -tclargs {shlex.quote(dcp_container_path)} "
            f"{shlex.quote(xdc_container_arg)} \"$ARTIFACTS_FILE\""
        )
        return await self._launch_job(
            stage="impl",
            input_path=dcp_rel_path,
            top_module=None,
            xdc_path=xdc_rel_path,
            part=None,
            pipeline_cmd=pipeline_cmd,
        )

    async def start_bitstream(
        self,
        routed_dcp_rel_path: str,
    ) -> VivadoJob:
        """Launch Stage 3: Bitstream generation from a routed `.dcp` checkpoint."""
        routed_container_path = (self._home / routed_dcp_rel_path).as_posix()
        pipeline_cmd = (
            "vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._bitstream_tcl)} \\\n"
            f"    -tclargs {shlex.quote(routed_container_path)} \"$ARTIFACTS_FILE\""
        )
        return await self._launch_job(
            stage="bitstream",
            input_path=routed_dcp_rel_path,
            top_module=None,
            xdc_path=None,
            part=None,
            pipeline_cmd=pipeline_cmd,
        )
        
    async def start_full_flow(
        self,
        rtl_rel_dir: str,
        top_module: str,
        xdc_rel_path: str,
        part: str,
    ) -> VivadoJob:
        """Launch the full chained workflow (synth -> impl -> bitstream) in one detached job."""
        rtl_container_dir = (self._home / rtl_rel_dir).as_posix()
        xdc_container_arg = self._resolve_xdc_container_arg(xdc_rel_path)

        # Chain the 3 standalone Tcl scripts inside the container so the pipeline
        # remains completely stateless and survives MCP server restarts.
        pipeline_cmd = (
            "vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._synth_tcl)} \\\n"
            f"    -tclargs {shlex.quote(rtl_container_dir)} "
            f"{shlex.quote(top_module)} {shlex.quote(part)} \"$ARTIFACTS_FILE\" && \\\n"
            '  SYNTH_DCP="$(grep \'^SYNTH_DCP=\' "$ARTIFACTS_FILE" | tail -n 1 | cut -d= -f2-)" && \\\n'
            '  test -n "$SYNTH_DCP" && \\\n'
            "  vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._impl_tcl)} \\\n"
            f"    -tclargs \"$SYNTH_DCP\" {shlex.quote(xdc_container_arg)} \"$ARTIFACTS_FILE\" && \\\n"
            '  ROUTED_DCP="$(grep \'^ROUTED_DCP=\' "$ARTIFACTS_FILE" | tail -n 1 | cut -d= -f2-)" && \\\n'
            '  test -n "$ROUTED_DCP" && \\\n'
            "  vivado -mode batch -nojournal -nolog \\\n"
            f"    -source {shlex.quote(self._bitstream_tcl)} \\\n"
            '    -tclargs "$ROUTED_DCP" "$ARTIFACTS_FILE"'
        )

        return await self._launch_job(
            stage="full",
            input_path=rtl_rel_dir,
            top_module=top_module,
            xdc_path=xdc_rel_path,
            part=part,
            pipeline_cmd=pipeline_cmd,
        )

    async def get_job_status(self, job_id: str, tail_lines: int = 30) -> VivadoJob:
        """Inspect a Vivado job's state, artifacts, elapsed time, and trailing log lines.

        Fetches all six persisted state pieces (`meta.json`, `exit_code`, `finished_at`,
        process liveness, `artifacts.env`, and `vivado.log` tail) in a single `docker exec`
        round-trip delimited by `_FIELD_SEP`, keeping polling stateless and resilient to
        MCP server restarts.

        Args:
            job_id: Unique job identifier returned by any `start_*` method.
            tail_lines: Number of trailing lines to read from `vivado.log`.

        Returns:
            VivadoJob reflecting the latest execution status, parsed artifacts,
            elapsed duration, exit code, and trailing log lines.

        Raises:
            KeyError: If `job_id` fails allowlist validation or has no `meta.json`.
            RuntimeError: If `docker exec` fails or the framed output is malformed.
        """
        # Strip whitespace and enforce the strict regex allowlist before touching any
        # container path (prevents path traversal or shell injection from LLM inputs).
        clean_id = job_id.strip()
        if not self._JOB_ID_RE.match(clean_id):
            raise KeyError(f"Job '{job_id}' not found.")

        job_dir = (self._home / ".mcp_jobs" / clean_id).as_posix()
        sep = self._FIELD_SEP

        # Collect all 6 job fields in one shell invocation to avoid 6 separate `docker exec`
        # calls per poll:
        #   [0] meta.json       -> immutable job parameters & start timestamp (exit 44 if missing)
        #   [1] exit_code       -> final RC written atomically on completion, or "NONE"
        #   [2] finished_at     -> container Unix epoch at completion, or "NONE"
        #   [3] process state   -> `kill -0` checks if the PID still exists without killing it:
        #                          "ALIVE" (running), "DEAD" (exited/killed), "STARTING" (no pid yet)
        #   [4] artifacts.env   -> KEY=VALUE build outputs (`-s` checks file exists AND is non-empty)
        #   [5] vivado.log tail -> last N lines of stdout/stderr (placed last for safe splitting)
        inspect_cmd = (
            f"JOB_DIR={shlex.quote(job_dir)}\n"
            'if [ ! -f "$JOB_DIR/meta.json" ]; then exit 44; fi\n'
            'cat "$JOB_DIR/meta.json"\n'
            f"printf '\\n{sep}\\n'\n"
            'if [ -f "$JOB_DIR/exit_code" ]; then cat "$JOB_DIR/exit_code"; else printf "NONE"; fi\n'
            f"printf '\\n{sep}\\n'\n"
            'if [ -f "$JOB_DIR/finished_at" ]; then cat "$JOB_DIR/finished_at"; else printf "NONE"; fi\n'
            f"printf '\\n{sep}\\n'\n"
            'if [ -f "$JOB_DIR/pid" ] && kill -0 "$(cat "$JOB_DIR/pid")" 2>/dev/null; then '
            'printf "ALIVE"; '
            'elif [ -f "$JOB_DIR/pid" ]; then printf "DEAD"; '
            'else printf "STARTING"; fi\n'
            f"printf '\\n{sep}\\n'\n"
            'if [ -s "$JOB_DIR/artifacts.env" ]; then cat "$JOB_DIR/artifacts.env"; else printf "NONE"; fi\n'
            f"printf '\\n{sep}\\n'\n"
            f'if [ -f "$JOB_DIR/vivado.log" ] && [ {int(tail_lines)} -gt 0 ]; then '
            f'tail -n {int(tail_lines)} "$JOB_DIR/vivado.log"; fi\n'
        )

        # Exit code 44 is our custom sentinel meaning the job folder / meta.json does not exist;
        # any other non-zero exit code indicates a real Docker/shell failure.
        rc, out = await self._run_docker(["bash", "-lc", inspect_cmd])
        if rc == 44:
            raise KeyError(f"Job '{clean_id}' not found.")
        if rc != 0:
            raise RuntimeError(
                f"Failed to read status for job '{clean_id}': {out.strip()}"
            )

        # Split on exactly 5 separator boundaries (`maxsplit=5` -> 6 chunks) so chunk [5]
        # (`vivado.log`) stays intact even if Vivado output ever contains `_FIELD_SEP`.
        parts = out.split(f"\n{sep}\n", maxsplit=5)
        if len(parts) != 6:
            raise RuntimeError(
                f"Unexpected status output format for job '{clean_id}'."
            )

        meta = json.loads(parts[0])
        exit_code_raw = parts[1].strip()
        finished_at_raw = parts[2].strip()
        proc_state = parts[3].strip()
        artifacts_raw = parts[4]
        log_raw = parts[5]

        started_at = float(meta["started_at"])
        finished_at = float(finished_at_raw) if finished_at_raw != "NONE" else None
        exit_code = int(exit_code_raw) if exit_code_raw != "NONE" else None

        # Resolve job status by strict priority:
        # 1. `exit_code` exists -> run.sh finished cleanly (0 = succeeded, non-zero = failed).
        # 2. No `exit_code`, but PID is alive (or job started < 10s ago and `pid` file hasn't
        #    been flushed yet under detached startup) -> still running.
        # 3. No `exit_code` and PID is gone (e.g., OOM kill, SIGKILL, container restart) ->
        #    treat as abnormal failure with synthetic exit_code = -1.
        if exit_code is not None:
            status = "succeeded" if exit_code == 0 else "failed"
        elif proc_state == "ALIVE" or (
            proc_state == "STARTING" and (time.time() - started_at) < 10.0
        ):
            status = "running"
        else:
            status = "failed"
            exit_code = -1

        # Use `finished_at` once completed so elapsed time freezes; clamp to >= 0.0 to
        # guard against minor clock drift between the macOS host and the Linux container.
        end_ts = finished_at or time.time()
        elapsed_seconds = max(0.0, round(end_ts - started_at, 2))

        artifacts = self._parse_artifacts(artifacts_raw)
        # Strip trailing '\r' in case Vivado emits CRLF progress lines.
        log_tail = [line.rstrip("\r") for line in log_raw.splitlines()] if log_raw else []

        return VivadoJob(
            job_id=meta["job_id"],
            stage=meta["stage"],
            status=status,
            input_path=meta["input_path"],
            top_module=meta.get("top_module"),
            xdc_path=meta.get("xdc_path"),
            part=meta.get("part"),
            elapsed_seconds=elapsed_seconds,
            exit_code=exit_code,
            artifacts=artifacts,
            log_tail=log_tail,
        )