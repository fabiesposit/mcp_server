"""Centralized, immutable configuration layer for the MCP server.

Defines ServerConfig as a frozen dataclass that loads environment-variable
overrides with sensible defaults for the MCP server identity, the OrbStack
Docker container running Vivado, the Xilinx environment and Tcl workflow
script paths, the default target FPGA part, and the openFPGALoader flashing
backend settings.
"""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class ServerConfig:
    server_name: str = "fpga-vivado-mcp"
    vivado_container: str = os.getenv("VIVADO_CONTAINER", "vivado_container")
    vivado_container_user: str = os.getenv("VIVADO_CONTAINER_USER", "user")
    vivado_container_home: str = os.getenv("VIVADO_CONTAINER_HOME", "/home/user")
    vivado_settings: str = os.getenv(
        "VIVADO_SETTINGS",
        "/home/user/Xilinx/Vivado/2024.1/settings64.sh",
    )
    vivado_synth_tcl_script: str = os.getenv(
        "VIVADO_SYNTH_TCL_SCRIPT",
        os.getenv("VIVADO_TCL_SCRIPT", "/home/user/scripts/mcp_synth_rtl.tcl"),
    )
    vivado_impl_tcl_script: str = os.getenv(
        "VIVADO_IMPL_TCL_SCRIPT",
        "/home/user/scripts/mcp_impl_dcp.tcl",
    )
    vivado_bitstream_tcl_script: str = os.getenv(
        "VIVADO_BITSTREAM_TCL_SCRIPT",
        "/home/user/scripts/mcp_write_bitstream.tcl",
    )
    default_fpga_part: str = os.getenv("DEFAULT_FPGA_PART", "xc7a100tcsg324-1")

    ### ---- flashing bitstream on fpga ---- ###

    # FPGA flashing settings ("local" = host macOS/Linux, "docker" = OrbStack USB passthrough)
    flash_backend: str = os.getenv("FLASH_BACKEND", "local")
    # Host directory mounted as /home/user inside the container (used only when flash_backend="local")
    host_workspace_root: str = os.getenv("HOST_WORKSPACE_ROOT", "/Users/fabioesposito/FPGA_Tools/vivado-on-silicon-mac-main",)
    openfpgaloader_bin: str = os.getenv("OPENFPGALOADER_BIN", "openFPGALoader")
    default_fpga_board: str = os.getenv("DEFAULT_FPGA_BOARD", "nexys_a7_100")
    flash_timeout_seconds: float = float(os.getenv("FLASH_TIMEOUT_SECONDS", "60"))
    
    ### ---- JTAG / OpenOCD + GDB debugging ---- ###

    debug_backend: str = os.getenv("DEBUG_BACKEND", "local")
    openocd_bin: str = os.getenv("OPENOCD_BIN", "openocd")
    gdb_bin: str = os.getenv("GDB_BIN", "riscv64-elf-gdb")
    # Default relative path under host_workspace_root to the OpenOCD BSCANE2 .cfg
    default_openocd_cfg: str = os.getenv("DEFAULT_OPENOCD_CFG", "")
    openocd_gdb_port: int = int(os.getenv("OPENOCD_GDB_PORT", "3333"))
    debug_timeout_seconds: float = float(os.getenv("DEBUG_TIMEOUT_SECONDS", "15.0"))