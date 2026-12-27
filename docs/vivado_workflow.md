# Vivado Workflow & Container Internals

This document covers the internal mechanics of `DockerVivadoAdapter`, the stateless `.mcp_jobs/` persistence model, `run.sh`, single-round-trip polling, and the Vivado Non-Project Mode artifacts generated under `<project>.runs/`.

---

## 1. Stateless Job Persistence (`.mcp_jobs/<job_id>/`)

Vivado synthesis and Place & Route can run for minutes. Rather than keeping job state in Python memory, `DockerVivadoAdapter` persists all job state on the container filesystem under `<container_home>/.mcp_jobs/<job_id>/` (where `job_id` is an 8-character random hex UUID).

Each job directory contains:

| File | Purpose |
| :--- | :--- |
| `meta.json` | Immutable JSON written before launch: `job_id`, `stage`, `input_path`, `top_module`, `xdc_path`, `part`, and host `started_at` timestamp. |
| `run.sh` | Generated bash wrapper launched detached via `docker exec -d`. |
| `pid` | Container PID of the running `run.sh` process (`echo $$ > pid`). |
| `vivado.log` | Combined `stdout` + `stderr` from `source settings64.sh` and `vivado`. |
| `artifacts.env` | `KEY=VALUE` outputs appended by the Tcl scripts (`TOP_MODULE`, `STAGE_COMPLETED`, `SYNTH_DCP`, `ROUTED_DCP`, `WNS_NS`, `BITSTREAM_PATH`, etc.). |
| `finished_at` | Container Unix epoch timestamp written when `pipeline_cmd` exits. |
| `exit_code` | Final exit status, written atomically (`exit_code.tmp` → `mv`). |

Because nothing lives in MCP server RAM, **Vivado jobs continue running undisturbed even if the MCP client restarts the Python server between chat turns**.

---

## 2. Why `run.sh` Exists

`DockerVivadoAdapter._launch_job` generates `run.sh` and executes it detached (`docker exec -d`) for five reasons:

1. **Environment initialization:** Sources `VIVADO_SETTINGS` (`settings64.sh`) inside the container before invoking `vivado`.
2. **Process liveness tracking:** Writes `$$` to `pid` so polling can probe liveness non-destructively via `kill -0`.
3. **Unified log capture:** Groups `source` and `vivado` in `{ ... } > "$JOB_DIR/vivado.log" 2>&1` so both environment errors and Vivado output land in one file.
4. **Stateless `full` pipeline chaining:** For `start_full_bitstream_flow`, `run.sh` chains all three Tcl scripts with `&&`, extracting `SYNTH_DCP` and `ROUTED_DCP` from `artifacts.env` between stages. If any stage fails, subsequent stages are skipped while partial artifacts remain readable.
5. **Atomic completion signaling:** Writes the exit code to `exit_code.tmp` and renames it via `mv` to `exit_code` so a concurrent poll never reads a half-written file.

---

## 3. Single-Round-Trip Polling (`get_job_status`)

When `get_vivado_job_status(job_id, tail_lines)` is called:

1. `VivadoService.get_status` clamps `tail_lines` to `[0, 150]`.
2. `DockerVivadoAdapter.get_job_status` validates `job_id` against `^[A-Za-z0-9_-]{1,32}$` (preventing path traversal and shell injection).
3. It runs a **single `docker exec`** that prints all 6 state fields (`meta.json`, `exit_code`, `finished_at`, PID state `ALIVE`/`DEAD`/`STARTING`, `artifacts.env`, and `tail -n <tail_lines> vivado.log`) separated by `_FIELD_SEP = "__MCP_FIELD_SEP__"`.
   * If `meta.json` does not exist, the shell exits with sentinel code `44`, which Python converts into `KeyError` → MCP `ToolError`.
4. Python splits stdout with `maxsplit=5` (preserving `vivado.log` intact as the 6th chunk even if the log ever contained the separator), decodes UTF-8 with `errors="replace"`, and resolves `status` by strict priority:
   * `exit_code` present → `"succeeded"` (`0`) or `"failed"` (non-zero).
   * No `exit_code`, PID is `ALIVE` (or `STARTING` within 10s of launch) → `"running"`.
   * No `exit_code` and PID is `DEAD` (e.g., OOM kill / `SIGKILL` / container restart) → `"failed"` with synthetic `exit_code = -1`.

### Live Log Streaming (`fconfigure stdout -buffering line`)

When a process's `stdout` is redirected to a file (`vivado.log`) instead of a TTY, the OS/Tcl runtime defaults to block buffering (4–8 KB). Enabling `fconfigure stdout -buffering line` in the Tcl scripts forces every line to flush immediately to `vivado.log`, so polling shows real-time progress.

---

## 4. Example `VivadoJob` Response DTO

```json
{
  "job_id": "a1b2c3d4",
  "stage": "impl",
  "status": "succeeded",
  "input_path": "projects/my_design/my_design.runs/synth_1/top_module.dcp",
  "top_module": null,
  "xdc_path": "auto",
  "part": null,
  "elapsed_seconds": 124.45,
  "exit_code": 0,
  "artifacts": {
    "resolved_top_module": "top_module",
    "stage_completed": "impl",
    "xdc_files": ["projects/my_design/my_design.srcs/constrs_1/board_master.xdc"],
    "synth_dcp": null,
    "synth_util_rpt": null,
    "routed_dcp": "projects/my_design/my_design.runs/impl_1/top_module_routed.dcp",
    "impl_util_rpt": "projects/my_design/my_design.runs/impl_1/top_module_utilization_placed.rpt",
    "timing_rpt": "projects/my_design/my_design.runs/impl_1/top_module_timing_summary_routed.rpt",
    "drc_rpt": "projects/my_design/my_design.runs/impl_1/top_module_drc_routed.rpt",
    "wns_ns": 6.588,
    "timing_met": true,
    "bitstream_path": null
  },
  "log_tail": ["... last N lines of vivado.log ..."]
}
```

---

## 5. Vivado Non-Project Mode & `.runs/` Artifacts

Vivado is invoked with `vivado -mode batch -nojournal -nolog` (**Non-Project Mode**), keeping the design in memory and writing only explicitly requested checkpoints, reports, and bitstreams.

To stay aligned with standard Vivado GUI projects, the Tcl scripts mirror the `<project>.runs/` layout:

```text
<rtl_dir>/
└── <proj_name>.runs/
    ├── synth_1/
    │   ├── <top>.dcp
    │   └── <top>_utilization_synth.rpt
    └── impl_1/
        ├── <top>_routed.dcp
        ├── <top>_utilization_placed.rpt
        ├── <top>_timing_summary_routed.rpt
        ├── <top>_drc_routed.rpt
        └── <top>.bit
```

The Tcl source-collection helpers (`collect_rtl_files` in `mcp_synth_rtl.tcl` and `collect_xdc_files` in `mcp_impl_dcp.tcl`) explicitly skip `*.runs`, `*.cache`, `*.sim`, and `sim_1` so generated stubs or copied constraints are never re-imported as user sources on subsequent runs.

### Artifact Reference

* **`<top>.dcp` (`synth_1/`):** Post-synthesis Design Checkpoint (EDIF netlist + metadata). Passed directly to `start_implementation`.
* **`<top>_utilization_synth.rpt` (`synth_1/`):** Early LUT, FF, BRAM, DSP, and IOB estimates; useful for spotting unintended latches.
* **`<top>_routed.dcp` (`impl_1/`):** Post-implementation checkpoint (`opt_design` → `place_design` → `phys_opt_design` → `route_design`) embedding placement, routing, timing, and `.xdc` constraints. Sole input required by `start_bitstream_generation`.
* **`<top>_utilization_placed.rpt` (`impl_1/`):** Actual post-placement resource usage and `Bonded IOB Fixed` counts.
* **`<top>_timing_summary_routed.rpt` (`impl_1/`):** Static Timing Analysis (WNS, WHS, WPWS, critical paths). `DockerVivadoAdapter` parses `WNS_NS` into `wns_ns` and sets `timing_met = (wns_ns >= 0.0)`.
* **`<top>_drc_routed.rpt` (`impl_1/`):** Design Rule Check report; flags blocking errors such as unconstrained pins (`UCIO-1` / `NSTD-1`).
* **`<top>.bit` (`impl_1/`):** Final FPGA configuration bitstream ready for `flash_bitstream`.