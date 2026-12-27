"""Application entry point and composition root for the FPGA Vivado MCP server.

Configures logging to stderr so stdout remains exclusively dedicated to the
stdio JSON-RPC protocol. Instantiates and wires together the architectural
layers (ServerConfig, Vivado/Flash adapters, services, and MCP tools) inside
the MCPServer instance, then starts the server event loop.
"""

import logging
import sys

from mcp.server import MCPServer

# Core & Protocols
from fpga_mcp.adapters.base import DebugAdapter, FlashAdapter
from fpga_mcp.config import ServerConfig

# Vivado (Synthesis / Impl / Bitstream)
from fpga_mcp.adapters.vivado_adapter import DockerVivadoAdapter
from fpga_mcp.services.vivado_service import VivadoService
from fpga_mcp.tools.vivado_tools import register_vivado_tools

# Flash (openFPGALoader)
from fpga_mcp.adapters.flash_adapter import (
    DockerOpenFPGALoaderAdapter,
    LocalOpenFPGALoaderAdapter,
)
from fpga_mcp.services.flash_service import FlashService
from fpga_mcp.tools.flash_tools import register_flash_tools

# Debug (OpenOCD + RISC-V GDB)
from fpga_mcp.adapters.debug_adapter import LocalOpenOCDGdbAdapter
from fpga_mcp.services.debug_service import DebugService
from fpga_mcp.tools.debug_tools import register_debug_tools

logging.basicConfig(stream=sys.stderr, level=logging.INFO)


def _create_flash_adapter(cfg: ServerConfig) -> FlashAdapter:
    """Instantiate the concrete flash adapter based on FLASH_BACKEND ('local' or 'docker')."""
    backend = cfg.flash_backend.strip().lower()
    if backend == "local":
        return LocalOpenFPGALoaderAdapter(
            workspace_root=cfg.host_workspace_root,
            binary=cfg.openfpgaloader_bin,
            timeout_seconds=cfg.flash_timeout_seconds,
        )
    if backend == "docker":
        return DockerOpenFPGALoaderAdapter(
            container_name=cfg.vivado_container,
            container_user=cfg.vivado_container_user,
            container_home=cfg.vivado_container_home,
            binary=cfg.openfpgaloader_bin,
            timeout_seconds=cfg.flash_timeout_seconds,
        )
    raise ValueError(
        f"Unsupported FLASH_BACKEND '{cfg.flash_backend}'. Expected 'local' or 'docker'."
    )
    
def _create_debug_adapter(cfg: ServerConfig) -> DebugAdapter:
    """Instantiate the concrete debug adapter based on DEBUG_BACKEND."""
    backend = cfg.debug_backend.strip().lower()
    if backend == "local":
        return LocalOpenOCDGdbAdapter(
            workspace_root=cfg.host_workspace_root,
            openocd_bin=cfg.openocd_bin,
            gdb_bin=cfg.gdb_bin,
            gdb_port=cfg.openocd_gdb_port,
            default_timeout_seconds=cfg.debug_timeout_seconds,
        )
    raise ValueError(
        f"Unsupported DEBUG_BACKEND '{cfg.debug_backend}'. Expected 'local'."
    )


def create_server(config: ServerConfig | None = None) -> MCPServer:
    cfg = config or ServerConfig()
    mcp = MCPServer(cfg.server_name)

    # Vivado (Synthesis / Impl / Bitstream)
    
    vivado_adapter = DockerVivadoAdapter(
        container_name=cfg.vivado_container,
        container_user=cfg.vivado_container_user,
        container_home=cfg.vivado_container_home,
        settings_script=cfg.vivado_settings,
        synth_tcl_script=cfg.vivado_synth_tcl_script,
        impl_tcl_script=cfg.vivado_impl_tcl_script,
        bitstream_tcl_script=cfg.vivado_bitstream_tcl_script,
    )
    vivado_service = VivadoService(
        adapter=vivado_adapter,
        default_part=cfg.default_fpga_part,
    )
    register_vivado_tools(mcp, vivado_service)

    # Flash (openFPGALoader)
    
    flash_adapter = _create_flash_adapter(cfg)
    flash_service = FlashService(
        adapter=flash_adapter,
        default_board=cfg.default_fpga_board,
    )
    register_flash_tools(mcp, flash_service)
    
    # Debug (OpenOCD + RISC-V GDB)

    debug_adapter = _create_debug_adapter(cfg)
    debug_service = DebugService(
        adapter=debug_adapter,
        default_openocd_cfg=cfg.default_openocd_cfg,
        default_timeout_seconds=cfg.debug_timeout_seconds,
    )
    register_debug_tools(mcp, debug_service)

    return mcp


mcp = create_server()

# stdin -> requests from MCP Client to the MCP Server
# stdout -> responses from the MCP Server towards the MCP Client
# stderr -> errors redirected from the MCP Server towards the MCP Client
# errors travel on a different channel because they are not JSON-RPC

if __name__ == "__main__":
    mcp.run()  # starts asyncio event loop, binds stdio, and listens until the client closes the connection