"""ZBrush MCP Server - Model Context Protocol server for ZBrush control.

This MCP server provides AI agents with comprehensive control over ZBrush
through the Python SDK, enabling automated 3D modeling, sculpting, and
rendering workflows.

Environment Variables:
    ZBRUSH_BRIDGE_MODE: Communication mode (socket, file, batch)
    ZBRUSH_HOST: Host for socket mode (default: localhost)
    ZBRUSH_PORT: Port for socket mode (default: 9877)
    ZBRUSH_FILE_DIR: Directory for file-based communication
    ZBRUSH_TIMEOUT: Command timeout in seconds (default: 60)
    ZBRUSH_PATH: Path to ZBrush executable (for batch mode)
"""

import asyncio
from collections import deque
import json
import logging
from functools import wraps
import os
import re
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator, List, Literal, Optional

from mcp.server.fastmcp import Context, FastMCP, Image
from pydantic import BaseModel, Field

from src.zbrush_mcp.win32_dialogs import auto_fill_zbrush_save_dialog

from src.zbrush_mcp import (
    ZBrushClient,
    # Models
    Color,
    Vector3,
    StrokePoint,
    # Scene
    NewDocumentRequest,
    LoadProjectRequest,
    SaveProjectRequest,
    DocumentSettingsRequest,
    # Subtool
    ListSubtoolsRequest,
    SelectSubtoolRequest,
    CreateSubtoolRequest,
    DuplicateSubtoolRequest,
    SubtoolVisibilityRequest,
    RenameSubtoolRequest,
    # Transform
    GetTransformRequest,
    SetTransformRequest,
    MoveRequest,
    RotateRequest,
    ScaleRequest,
    # Sculpting
    SelectBrushRequest,
    BrushSettingsRequest,
    PerformStrokeRequest,
    PerformStrokesRequest,
    # Mesh
    SubdivideRequest,
    DecimateRequest,
    GetMeshInfoRequest,
    DynameshRequest,
    ZRemesherRequest,
    # Masking
    MaskAllRequest,
    ClearMaskRequest,
    InvertMaskRequest,
    MaskByFeatureRequest,
    BlurMaskRequest,
    SharpenMaskRequest,
    GrowMaskRequest,
    ShrinkMaskRequest,
    # Material
    ApplyMaterialRequest,
    FillColorRequest,
    GenerateMapRequest,
    MapType,
    # Render
    RenderBPRRequest,
    ExportViewportRequest,
    ExportMeshRequest,
    ImageFormat,
    ExportFormat,
    # Timeline
    SetTimelineFrameRequest,
    CreateKeyframeRequest,
    DeleteKeyframeRequest,
    RenderTurntableRequest,
    # Batch
    BatchDecimateRequest,
    BatchExportRequest,
    BatchSubdivideRequest,
    BatchApplyMaterialRequest,
)


# =============================================================================
# Logging Setup
# =============================================================================

def setup_mcp_logging():
    """Standard logging setup for MCP servers."""
    logger_name = os.getenv("LOGGER_NAME", "zbrush_mcp")
    logger_path = os.getenv("LOGGER_PATH")
    
    logger = logging.getLogger(logger_name)
    
    if logger_path and not logger.handlers:
        handler = logging.FileHandler(logger_path, mode='a')
        formatter = logging.Formatter(
            '%(asctime)s - %(name)s - %(levelname)s - %(funcName)s:%(lineno)d - %(message)s'
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    
    return logger


logger = setup_mcp_logging()


# =============================================================================
# MCP Request Models
# =============================================================================

# Scene Models
class ToolInput(BaseModel, extra="forbid", allow_inf_nan=False):
    """Reject misspelled options before they can select a destructive default."""


class ZBrushNewDocumentRequest(ToolInput):
    """Request to create a new ZBrush document."""
    width: int = Field(2048, ge=256, le=8192, description="Document width in pixels")
    height: int = Field(2048, ge=256, le=8192, description="Document height in pixels")
    clear_existing: bool = Field(True, description="Whether to clear existing content")


class ZBrushLoadProjectRequest(ToolInput):
    """Request to load a ZBrush project."""
    filepath: str = Field(..., description="Path to the ZBrush project file (.ZPR)")


class ZBrushSaveProjectRequest(ToolInput):
    """Request to save the current project."""
    filepath: Optional[str] = Field(None, description="Path to save to (None for current)")


# Subtool Models
class ZBrushListSubtoolsRequest(ToolInput):
    """Request to list subtools."""
    include_hidden: bool = Field(True, description="Include hidden subtools")
    include_poly_count: bool = Field(False, description="Include polygon counts")


class ZBrushSelectSubtoolRequest(ToolInput):
    """Request to select a subtool."""
    index: Optional[int] = Field(None, description="Subtool index to select")
    name: Optional[str] = Field(None, description="Subtool name to select")


class ZBrushCreateSubtoolRequest(ToolInput):
    """Request to create a new subtool."""
    primitive: Literal["sphere", "cube", "cylinder", "plane", "cone", "torus"] = Field(
        "sphere", description="Primitive type to create"
    )
    name: Optional[str] = Field(None, description="Name for the new subtool")


class ZBrushDuplicateSubtoolRequest(ToolInput):
    """Request to duplicate a subtool."""
    source_index: Optional[int] = Field(None, description="Index of subtool to duplicate")
    new_name: Optional[str] = Field(None, description="Name for the duplicate")


class ZBrushDeleteSubtoolRequest(ToolInput):
    """Request to delete one subtool after checking its ID."""
    subtool_id: Optional[int] = None
    confirm: bool = Field(False, strict=True)
    index: Optional[int] = Field(None, description="Index of subtool to delete")


class ZBrushSubtoolVisibilityRequest(ToolInput):
    """Request to change subtool visibility."""
    index: Optional[int] = Field(None, description="Subtool index")
    visible: bool = Field(..., description="Whether to show or hide")


class ZBrushRenameSubtoolRequest(ToolInput):
    """Request to rename a subtool."""
    index: Optional[int] = Field(None, description="Subtool index")
    new_name: str = Field(..., description="New name for the subtool")


# Transform Models
class ZBrushVector3(ToolInput):
    """3D vector for positions, rotations, scales."""
    x: float = Field(..., description="X component")
    y: float = Field(..., description="Y component")
    z: float = Field(..., description="Z component")


class ZBrushGetTransformRequest(ToolInput):
    """Request to get transform of a subtool."""
    subtool_index: Optional[int] = Field(None, description="Subtool index (None=current)")


class ZBrushSetTransformRequest(ToolInput):
    """Request to set transform of a subtool."""
    subtool_index: Optional[int] = Field(None, description="Subtool index (None=current)")
    position: Optional[ZBrushVector3] = Field(None, description="New position")
    rotation: Optional[ZBrushVector3] = Field(None, description="New rotation in degrees")
    scale: Optional[ZBrushVector3] = Field(None, description="New scale")


class ZBrushMoveRequest(ToolInput):
    """Request to move a subtool."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    offset_x: float = Field(0.0, description="X offset")
    offset_y: float = Field(0.0, description="Y offset")
    offset_z: float = Field(0.0, description="Z offset")


class ZBrushRotateRequest(ToolInput):
    """Request to rotate a subtool."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    angle_x: float = Field(0.0, description="X rotation in degrees")
    angle_y: float = Field(0.0, description="Y rotation in degrees")
    angle_z: float = Field(0.0, description="Z rotation in degrees")


class ZBrushScaleRequest(ToolInput):
    """Request to scale a subtool."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    factor_x: float = Field(1.0, description="X scale factor")
    factor_y: float = Field(1.0, description="Y scale factor")
    factor_z: float = Field(1.0, description="Z scale factor")
    uniform: bool = Field(False, description="Use X factor for all axes")


# Sculpting Models
class ZBrushSelectBrushRequest(ToolInput):
    """Request to select a sculpting brush."""
    brush_name: str = Field(..., description="Name of the brush to select")


class ZBrushBrushSettingsRequest(ToolInput):
    """Request to modify brush settings."""
    size: Optional[int] = Field(None, ge=1, le=1000, description="Brush size (1-1000)")
    intensity: Optional[float] = Field(None, ge=0.0, le=100.0, description="Brush Z Intensity (0-100)")
    focal_shift: Optional[int] = Field(None, ge=-100, le=100, description="Focal shift (-100 to 100)")
    zadd: Optional[bool] = Field(None, description="Add mode")
    zsub: Optional[bool] = Field(None, description="Subtract mode")
    rgb: Optional[bool] = Field(None, description="Enable RGB painting")


class ZBrushStrokePoint(ToolInput):
    """A single point in a sculpting stroke."""
    x: float = Field(..., description="X canvas coordinate")
    y: float = Field(..., description="Y canvas coordinate")
    pressure: Literal[1.0] = 1.0


class ZBrushPerformStrokeRequest(ToolInput):
    """Request to perform a sculpting stroke."""
    points: List[ZBrushStrokePoint] = Field(..., min_length=2, description="Stroke points")
    brush_name: Optional[str] = Field(None, description="Brush to use")
    brush_size: Optional[int] = Field(None, description="Override brush size")
    brush_intensity: Optional[float] = Field(None, description="Override intensity")


# Mesh Models
class ZBrushSubdivideRequest(ToolInput):
    """Request to subdivide mesh."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    levels: int = Field(1, ge=1, le=5, description="Subdivision levels to add")
    smooth: bool = Field(True, description="Apply smoothing")


class ZBrushDecimateRequest(ToolInput):
    """Request to decimate mesh."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    target_percentage: float = Field(50.0, ge=1.0, le=100.0, description="Target poly %")


class ZBrushGetMeshInfoRequest(ToolInput):
    """Request to get mesh information."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    include_geometry_stats: bool = Field(True, description="Include area/volume")


class ZBrushDynameshRequest(ToolInput):
    """Request to apply Dynamesh."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    resolution: int = Field(128, ge=8, le=2048, description="Dynamesh resolution")


class ZBrushZRemesherRequest(ToolInput):
    """Request to apply ZRemesher."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    target_poly_count: float = Field(
        5.0, ge=0.1, le=100.0, description="Target poly count in thousands (0.1-100.0)"
    )
    adaptive: bool = Field(True, description="Use adaptive size")


# Masking Models
class ZBrushMaskAllRequest(ToolInput):
    """Request to mask entire mesh."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    intensity: float = Field(1.0, ge=1.0, le=1.0, description="Only full mask intensity is supported")


class ZBrushClearMaskRequest(ToolInput):
    """Request to clear mask."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")


class ZBrushInvertMaskRequest(ToolInput):
    """Request to invert mask."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")


class ZBrushMaskByFeatureRequest(ToolInput):
    """Request to mask by geometric feature."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    feature: Literal["cavity", "peaks", "border", "smoothness", "intensity", "noise"] = Field(
        ..., description="Feature type to mask"
    )
    intensity: float = Field(1.0, ge=1.0, le=1.0, description="Only full mask intensity is supported")


class ZBrushBlurMaskRequest(ToolInput):
    """Request to blur mask."""
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    iterations: int = Field(1, ge=1, le=100, description="Blur iterations")


# Material Models
class ZBrushApplyMaterialRequest(ToolInput):
    """Request to apply a material."""
    material_name: str = Field(..., description="Material name")
    subtool_index: Optional[int] = Field(None, description="Subtool index")


class ZBrushColor(ToolInput):
    """RGB color value."""
    r: float = Field(0.0, ge=0.0, le=1.0, description="Red (0-1)")
    g: float = Field(0.0, ge=0.0, le=1.0, description="Green (0-1)")
    b: float = Field(0.0, ge=0.0, le=1.0, description="Blue (0-1)")


class ZBrushFillColorRequest(ToolInput):
    """Request to fill with color."""
    color: ZBrushColor = Field(..., description="Color to fill")
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    fill_mode: Literal["object"] = Field("object", description="Fill mode")


class ZBrushGenerateMapRequest(ToolInput):
    """Request to generate a texture map."""
    map_type: Literal["normal", "displacement"] = Field(
        ..., description="Map type"
    )
    subtool_index: Optional[int] = Field(None, description="Subtool index")
    resolution: int = Field(2048, ge=256, le=8192, description="Map resolution")



# Render Models
class ZBrushRenderBPRRequest(ToolInput):
    """Request to perform BPR render."""
    subsample: int = Field(1, ge=1, le=8, description="Antialiasing level")
    shadows: bool = Field(True, description="Enable shadows")
    ao: bool = Field(True, description="Enable ambient occlusion")


class ZBrushExportViewportRequest(ToolInput):
    """Request to export viewport image."""
    filepath: str = Field(..., description="Path to save the image")
    format: Literal["png", "psd", "jpg", "bmp", "tif"] = Field("png", description="Image format")
    render_bpr: bool = Field(False, description="Perform BPR render first")


class ZBrushCaptureViewportRequest(ToolInput):
    """Request to capture viewport for vision models."""
    crop: Optional[tuple[float, float, float, float]] = Field(
        None, description="Normalized viewport left, top, right, bottom. Cropped before resizing.")
    max_size: int = Field(800, ge=100, le=4096, description="Max image dimension")
    render_bpr: bool = Field(False, description="Perform BPR render first")


class ZBrushExportMeshRequest(ToolInput):
    """Request to export mesh."""
    filepath: str = Field(..., description="Path to save the mesh")
    format: Literal["obj", "fbx", "stl"] = Field("obj", description="Format")
    subtool_index: Optional[int] = Field(None, description="Subtool to export (None=current)")
    subdiv_level: Optional[int] = Field(None, description="Subdivision level to export (1=lowest, -1=highest)")
    export_all: bool = Field(False, description="Export all subtools (FBX only)")
    overwrite: bool = Field(False, description="Allow replacing the requested mesh file")


# Timeline Models
class ZBrushSetFrameRequest(ToolInput):
    """Request to set timeline frame."""
    frame: int = Field(..., ge=0, le=100, description="Timeline position in percent")


class ZBrushCreateKeyframeRequest(ToolInput):
    """Request to create keyframe."""
    frame: Optional[int] = Field(None, ge=0, le=100, description="Timeline position in percent")
    subtool_index: Optional[int] = Field(None, description="Subtool index")


class ZBrushRenderTurntableRequest(ToolInput):
    """Request to render turntable animation."""
    output_dir: str = Field(..., description="Output directory")
    frames: int = Field(36, ge=4, le=360, description="Number of frames")
    format: Literal["png", "jpg"] = Field("png", description="Image format")
    render_bpr: bool = Field(True, description="Use BPR render")


# Batch Models
class ZBrushBatchDecimateRequest(ToolInput):
    """Request to decimate multiple subtools."""
    subtool_indices: Optional[List[int]] = Field(None, description="Indices to process")
    target_percentage: float = Field(50.0, ge=1.0, le=100.0, description="Target poly %")
    skip_hidden: bool = Field(True, description="Skip hidden subtools")


class ZBrushBatchExportRequest(ToolInput):
    """Request to export multiple subtools."""
    output_dir: str = Field(..., description="Output directory")
    format: Literal["obj", "fbx", "stl"] = Field("obj", description="Format")
    subtool_indices: Optional[List[int]] = Field(None, description="Indices to export")
    skip_hidden: bool = Field(True, description="Skip hidden subtools")
    overwrite: bool = False
    name_prefix: str = Field("", description="Prefix for exported filenames")
    subdiv_level: Optional[int] = Field(None, description="Subdivision level to export (1=lowest, -1=highest)")


class ZBrushBatchSubdivideRequest(ToolInput):
    """Request to subdivide multiple subtools."""
    subtool_indices: Optional[List[int]] = Field(None, description="Indices to process")
    levels: int = Field(1, ge=1, le=3, description="Subdivision levels")
    skip_hidden: bool = Field(True, description="Skip hidden subtools")


class ZBrushBatchApplyMaterialRequest(ToolInput):
    """Request to apply material to multiple subtools."""
    material_name: str = Field(..., description="Material to apply")
    subtool_indices: Optional[List[int]] = Field(None, description="Indices to process")
    skip_hidden: bool = Field(True, description="Skip hidden subtools")


# =============================================================================
# MCP Context
# =============================================================================

class MCPContext:
    """Context holding the ZBrush client."""
    def __init__(self, client: ZBrushClient):
        self.client = client


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[MCPContext]:
    """Manage ZBrush client lifecycle."""
    client = ZBrushClient()
    logger.info(f"ZBrush MCP server starting with bridge mode: {client.config.bridge_mode}")
    
    try:
        try:
            await client.connect()
        except Exception as exc:
            logger.warning("ZBrush unavailable at startup: %s", exc)
        yield MCPContext(client=client)
    finally:
        await client.disconnect()
        logger.info("Disconnected from ZBrush")


# =============================================================================
# MCP Server
# =============================================================================

mcp = FastMCP("ZBrush", lifespan=lifespan)


_history = deque(maxlen=100)


def register_tool(fn):
    """Preserve direct Python results but signal failed tool calls to MCP clients."""
    @wraps(fn)
    async def invoke(*args, **kwargs):
        started = time.monotonic()
        record = {"tool": fn.__name__, "started": time.time(), "status": "in_progress"}
        if fn.__name__ != "zbrush_get_operation_history":
            _history.append(record)
        try:
            result = await fn(*args, **kwargs)
        except asyncio.CancelledError:
            record["status"] = "wait_cancelled"
            raise
        except (ValueError, KeyError, IndexError, OSError) as exc:
            record["status"] = "error"
            if fn.__module__.endswith(".sessions"):
                code, _, detail = str(exc).partition(":")
                if code not in {"SESSION_MISSING", "CACHE_LIMIT", "STALE_REVISION", "QUALITY_GATE"}:
                    code, detail = "SESSION_INPUT", str(exc)
                raise RuntimeError(json.dumps({"code":code, "message":detail.strip(),
                    "recovery":"Inspect open sessions, names, revision and file paths before retrying."})) from exc
            raise
        except Exception:
            record["status"] = "error"
            raise
        finally:
            record["duration_ms"] = round((time.monotonic()-started)*1000, 2)
        record["status"] = "returned"
        if isinstance(result, dict) and (
            result.get("error") or result.get("success") is False or result.get("failed", 0)
        ):
            record["status"] = "error"
            # Keep per-item failures for partial batches. Never replay completed edits.
            raise RuntimeError(json.dumps(result, ensure_ascii=False))
        return result

    from mcp.types import ToolAnnotations
    profile = os.getenv("ZBRUSH_TOOL_PROFILE", "advanced")
    name = fn.__name__.removeprefix("zbrush_")
    common = {"get_capabilities", "get_info", "get_mesh_info", "get_active_subtool",
              "startup_notice", "scene_snapshot", "get_bridge_activity", "list_subtools", "select_subtool", "see_viewport", "create_checkpoint",
              "get_dialog_state", "get_operation_history", "list_mesh_sessions", "undo", "redo"}
    categories = {
        "essential": (),
        "procedural": ("primitive", "append_mesh", "import_mesh", "analyze_mesh"),
        "geometry": ("mesh", "geometry", "selection", "region", "surface", "session",
                     "camera", "sculpt", "reference", "analysis", "job", "workflow", "raycast"),
        "sculpting": ("brush", "stroke", "mask", "sculpt", "surface", "region", "session",
                      "symmetry", "camera", "analysis", "reference", "subdiv"),
        "production": ("merge", "split", "polygroup", "folder", "autogroups", "group_visible", "checkpoint", "export", "map", "painter", "batch", "render", "capture", "mme",
                       "subtool", "validate", "workflow", "session", "project"),
    }
    if profile != "advanced":
        if profile not in categories:
            raise ValueError("Invalid ZBRUSH_TOOL_PROFILE")
        if name not in common and not any(k in name for k in categories[profile]):
            return fn
    readonly = name.startswith(("list_", "get_")) and name not in {"get_mesh_data","get_polygroups"}
    readonly |= name in {"analyze_mesh","compare_geometry","raycast","camera_query",
                         "surface_query","validate_sculpt","validate_batch","match_reference"}
    destructive = name in {"edit_subtool_by_id", "delete_subtools", "restore_checkpoint", "merge_subtools", "merge_visible", "merge_down", "rename_subtools", "move_to_folder", "reorder_subtools", "create_folder", "delete_subtool", "load_project", "new_document", "update_mesh",
                           "set_vertex_positions", "mesh_session", "batch_commands", "execute_python",
                           "decimate", "dynamesh", "zremesher", "press_button", "batch_decimate"}
    mcp.tool(annotations=ToolAnnotations(readOnlyHint=readonly, destructiveHint=destructive or None))(invoke)
    return fn



# =============================================================================
# Scene/Project Tools
# =============================================================================

class VertexEdit(ToolInput):
    index: int = Field(ge=0, strict=True)
    xyz: List[float] = Field(min_length=3, max_length=3)


class BridgeStep(ToolInput):
    action: Literal["get_mesh_info", "get_active_subtool", "list_subtools", "select_subtool",
                    "duplicate_subtool", "set_subdiv", "set_subtool_visibility", "get_transform",
                    "set_camera_view", "clear_mask", "invert_mask", "mesh_transfer",
                    "import_mesh", "append_mesh", "update_mesh"]
    params: dict = Field(default_factory=dict)


async def _geometry(ctx, command="mesh_transfer", **params):
    client = ctx.request_context.lifespan_context.client
    start = time.monotonic()
    try:
        response = await client.execute_raw(command, params)
    except Exception as exc:
        if "timed out" not in str(exc).lower():
            raise
        raise RuntimeError(json.dumps(dict(
            status="outcome_unknown", command=command, detail=str(exc),
            recovery="Check get_bridge_activity and get_dialog_state, then scene_snapshot. Do not replay."
        ))) from exc
    if response.get("status") != "success":
        raise RuntimeError(response.get("message", "Bridge rejected operation"))
    return {"success": True, **response["result"], "handler_ms": response.get("handler_ms"),
            "queue_ms": response.get("queue_ms"), "roundtrip_ms": round((time.monotonic()-start)*1000, 3)}


@register_tool
async def zbrush_import_mesh(filepath: str, ctx: Context, subtool_index: Optional[int] = None) -> dict:
    """Import a triangle/quad OBJ on a new duplicate using the specified subtool's scale."""
    return await _geometry(ctx, mode="append", filepath=filepath, subtool_index=subtool_index)


@register_tool
async def zbrush_append_mesh(filepath: str, ctx: Context, subtool_index: Optional[int] = None) -> dict:
    """Append OBJ as a separate active subtool. The original stays visible."""
    return await zbrush_import_mesh(filepath, ctx, subtool_index)


@register_tool
async def zbrush_get_mesh_data(filepath: str, ctx: Context, subtool_index: Optional[int] = None) -> dict:
    """Export level 1 to a new absolute OBJ or NPZ file. NPZ faces use zero-based indices and -1 triangle padding."""
    return await _geometry(ctx, mode="read", filepath=filepath, subtool_index=subtool_index)


@register_tool
async def zbrush_get_polygroups(ctx: Context, subtool_index: Optional[int] = None) -> dict:
    """Report base mesh OBJ group names and face counts. Requires group export enabled."""
    return await _geometry(ctx, mode="groups", subtool_index=subtool_index)


@register_tool
async def zbrush_update_mesh(filepath: str, ctx: Context, subtool_index: Optional[int] = None,
                             duplicate: bool = True, topology: Optional[str] = None, source_state: Optional[str] = None) -> dict:
    """Transfer positions from matching OBJ, using source_state from get_mesh_data to guard against stale edits (required in place)."""
    return await _geometry(ctx, source_state=source_state, mode="update", filepath=filepath, subtool_index=subtool_index,
                           duplicate=duplicate, topology=topology)


@register_tool
async def zbrush_set_vertex_positions(positions: List[VertexEdit], topology: str, ctx: Context,
                                       subtool_index: Optional[int] = None, duplicate: bool = True, source_state: Optional[str] = None) -> dict:
    """Set zero-based OBJ positions in export coordinates. In-place edits require source_state from get_mesh_data."""
    return await _geometry(ctx, source_state=source_state, mode="positions", positions=[p.model_dump() for p in positions],
                           topology=topology, subtool_index=subtool_index, duplicate=duplicate)


@register_tool
async def zbrush_mask_by_vertices(indices: List[int], topology: str, ctx: Context,
                                  subtool_index: Optional[int] = None, source_state: Optional[str] = None) -> dict:
    """Experimental GoZ mask on a duplicate. Zero-based base points. Inspect mask before editing."""
    return await _geometry(ctx, source_state=source_state, mode="mask", indices=indices, topology=topology, subtool_index=subtool_index)


@register_tool
async def zbrush_batch_commands(commands: List[BridgeStep], ctx: Context) -> dict:
    """Run up to 32 ordered actions in one request. Stops at first error without rollback."""
    return await _geometry(ctx, "batch_commands", commands=[c.model_dump() for c in commands])


@register_tool
async def zbrush_capture_views(directory: str, views: List[str], ctx: Context) -> dict:
    """Export named standard views into a new absolute directory and restore the transform."""
    return await _geometry(ctx, "capture_views", directory=directory, views=views)


@register_tool
async def zbrush_create_checkpoint(filepath: str, ctx: Context) -> dict:
    """Save As a new absolute .ZPR project. Changes the project's active save path."""
    if not os.path.isabs(filepath) or not filepath.lower().endswith(".zpr") or os.path.exists(filepath):
        raise ValueError("Choose an unused absolute .ZPR filename")
    return await zbrush_save_project(ZBrushSaveProjectRequest(filepath=filepath), ctx)


@register_tool
async def zbrush_get_dialog_state(ctx: Context) -> dict:
    """List visible Windows standard dialogs without dismissing them. Prime with get_info before long tasks."""
    from src.zbrush_mcp.win32_dialogs import dialog_state
    client = ctx.request_context.lifespan_context.client
    pid = client.last_pid or (await client.get_info()).pid
    return dialog_state(pid)


@register_tool
async def zbrush_get_info(ctx: Context) -> dict:
    """Get information about the connected ZBrush instance.
    
    Returns version, platform, and connection status.
    """
    client = ctx.request_context.lifespan_context.client
    try:
        info = await client.get_info()
        return {
            "version": info.version,
            "platform": info.platform,
            "memory_used_mb": info.memory_used,
            "total_memory_mb": info.total_memory_mb,
            "pid": info.pid,
            "bridge_version": info.bridge_version,
            "bridge_hash": info.bridge_hash,
            "is_connected": info.is_connected,
        }
    except Exception as e:
        logger.error(f"Failed to get ZBrush info: {e}")
        return {"error": str(e), "is_connected": False}


@register_tool
async def zbrush_new_document(request: ZBrushNewDocumentRequest, ctx: Context) -> dict:
    """Create a new ZBrush document with specified dimensions."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.scene.new_document(NewDocumentRequest(
            width=request.width,
            height=request.height,
            clear_existing=request.clear_existing,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to create document: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_load_project(request: ZBrushLoadProjectRequest, ctx: Context) -> dict:
    """Request a project load. Respond to any unsaved changes prompt in ZBrush and verify the scene."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.scene.load_project(LoadProjectRequest(
            filepath=request.filepath,
        ))
        return {"success": result.success, "message": result.message, **(result.data or {})}
    except Exception as e:
        logger.error(f"Failed to load project: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_save_project(request: ZBrushSaveProjectRequest, ctx: Context) -> dict:
    """Save the current ZBrush project."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.scene.save_project(SaveProjectRequest(
            filepath=request.filepath,
        ))
        return {"success": result.success, "message": result.message, **(result.data or {})}
    except Exception as e:
        logger.error(f"Failed to save project: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_document_info(ctx: Context) -> dict:
    """Get information about the current document."""
    client = ctx.request_context.lifespan_context.client
    try:
        info = await client.scene.get_document_info()
        return {
            "width": info.width,
            "height": info.height,
            "filepath": info.filepath,
            "modified": info.modified,
            "save_state_known": info.modified is not None,
        }
    except Exception as e:
        logger.error(f"Failed to get document info: {e}")
        return {"error": str(e)}


# =============================================================================
# Subtool Tools
# =============================================================================

@register_tool
async def zbrush_list_subtools(request: ZBrushListSubtoolsRequest, ctx: Context) -> dict:
    """List all subtools in the current tool.
    
    Returns subtool names, indices, visibility, and optionally polygon counts.
    """
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.list_subtools(ListSubtoolsRequest(
            include_hidden=request.include_hidden,
            include_poly_count=request.include_poly_count,
        ))
        return {
            "subtools": [
                {
                    "id": st.id,
                    "index": st.index,
                    "name": st.name,
                    "visible": st.visible,
                    "poly_count": st.poly_count,
                    "vertex_count": st.vertex_count,
                    "sdiv": st.subdivision_level,
                    "max_sdiv": st.max_subdivision_level,
                }
                for st in result.subtools
            ],
            "active_index": result.active_index,
            "total_count": result.total_count,
        }
    except Exception as e:
        logger.error(f"Failed to list subtools: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_select_subtool(request: ZBrushSelectSubtoolRequest, ctx: Context) -> dict:
    """Select a subtool by index or name."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.select_subtool(SelectSubtoolRequest(
            index=request.index,
            name=request.name,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to select subtool: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_create_subtool(request: ZBrushCreateSubtoolRequest, ctx: Context) -> dict:
    """Create a new subtool from a primitive shape."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.create_subtool(CreateSubtoolRequest(
            primitive=request.primitive,
            name=request.name,
        ))
        return {"success": result.success, "message": result.message, "data": result.data}
    except Exception as e:
        logger.error(f"Failed to create subtool: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_duplicate_subtool(request: ZBrushDuplicateSubtoolRequest, ctx: Context) -> dict:
    """Duplicate an existing subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.duplicate_subtool(DuplicateSubtoolRequest(
            source_index=request.source_index,
            new_name=request.new_name,
        ))
        return {"success": result.success, "message": result.message, **(result.data or {})}
    except Exception as e:
        logger.error(f"Failed to duplicate subtool: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_delete_subtool(request: ZBrushDeleteSubtoolRequest, ctx: Context) -> dict:
    """Delete one authorized SubTool. Prefer subtool_id. Requires confirm=true."""
    if request.subtool_id is None and request.index is None:
        raise ValueError("Specify a SubTool ID or index")
    if not request.confirm:
        return {"success": False, "status": "confirmation_required"}
    result = await _geometry(ctx, "delete_subtool", **request.model_dump())
    if not result.get("deleted"):
        result["success"] = False
    return result


@register_tool
async def zbrush_set_subtool_visibility(request: ZBrushSubtoolVisibilityRequest, ctx: Context) -> dict:
    """Show or hide a subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.set_visibility(SubtoolVisibilityRequest(
            index=request.index,
            visible=request.visible,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to set visibility: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_rename_subtool(request: ZBrushRenameSubtoolRequest, ctx: Context) -> dict:
    """Rename a subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.rename_subtool(RenameSubtoolRequest(
            index=request.index,
            new_name=request.new_name,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to rename subtool: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Transform Tools
# =============================================================================

@register_tool
async def zbrush_get_transform(request: ZBrushGetTransformRequest, ctx: Context) -> dict:
    """Get the current transform (position, rotation, scale) of a subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.transform.get_transform(GetTransformRequest(
            subtool_index=request.subtool_index,
        ))
        return {
            "position": {"x": result.position.x, "y": result.position.y, "z": result.position.z},
            "rotation": {"x": result.rotation.x, "y": result.rotation.y, "z": result.rotation.z},
            "scale": {"x": result.scale.x, "y": result.scale.y, "z": result.scale.z},
        }
    except Exception as e:
        logger.error(f"Failed to get transform: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_transform(request: ZBrushSetTransformRequest, ctx: Context) -> dict:
    """Set the transform (position, rotation, scale) of a subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        position = Vector3(x=request.position.x, y=request.position.y, z=request.position.z) if request.position else None
        rotation = Vector3(x=request.rotation.x, y=request.rotation.y, z=request.rotation.z) if request.rotation else None
        scale = Vector3(x=request.scale.x, y=request.scale.y, z=request.scale.z) if request.scale else None
        
        result = await client.transform.set_transform(SetTransformRequest(
            subtool_index=request.subtool_index,
            position=position,
            rotation=rotation,
            scale=scale,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to set transform: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_move(request: ZBrushMoveRequest, ctx: Context) -> dict:
    """Move a subtool by an offset."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.transform.move(MoveRequest(
            subtool_index=request.subtool_index,
            offset=Vector3(x=request.offset_x, y=request.offset_y, z=request.offset_z),
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to move: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_rotate(request: ZBrushRotateRequest, ctx: Context) -> dict:
    """Rotate a subtool by specified angles."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.transform.rotate(RotateRequest(
            subtool_index=request.subtool_index,
            angles=Vector3(x=request.angle_x, y=request.angle_y, z=request.angle_z),
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to rotate: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_scale(request: ZBrushScaleRequest, ctx: Context) -> dict:
    """Scale a subtool by specified factors."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.transform.scale(ScaleRequest(
            subtool_index=request.subtool_index,
            factors=Vector3(x=request.factor_x, y=request.factor_y, z=request.factor_z),
            uniform=request.uniform,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to scale: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Sculpting Tools
# =============================================================================

@register_tool
async def zbrush_select_brush(request: ZBrushSelectBrushRequest, ctx: Context) -> dict:
    """Select a sculpting brush by name.
    
    Common brushes: Standard, Clay, ClayBuildup, Move, Smooth, Inflate, 
    Pinch, Flatten, DamStandard, SnakeHook, Mask, ZModeler
    """
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.sculpting.select_brush(SelectBrushRequest(
            brush_name=request.brush_name,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to select brush: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_brush_settings(ctx: Context) -> dict:
    """Get current brush settings."""
    client = ctx.request_context.lifespan_context.client
    try:
        settings = await client.sculpting.get_brush_settings()
        return {
            "name": settings.name,
            "size": settings.size,
            "intensity": settings.intensity,
            "focal_shift": settings.focal_shift,
            "zadd": settings.zadd,
            "zsub": settings.zsub,
            "rgb": settings.rgb,
        }
    except Exception as e:
        logger.error(f"Failed to get brush settings: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_brush_settings(request: ZBrushBrushSettingsRequest, ctx: Context) -> dict:
    """Modify brush settings (size, intensity, focal shift, zadd/zsub, rgb)."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.sculpting.set_brush_settings(BrushSettingsRequest(
            size=request.size,
            intensity=request.intensity,
            focal_shift=request.focal_shift,
            zadd=request.zadd,
            zsub=request.zsub,
            rgb=request.rgb,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to set brush settings: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_perform_stroke(request: ZBrushPerformStrokeRequest, ctx: Context) -> dict:
    """Perform a sculpting stroke on the canvas.
    
    Provide a list of points with x, y coordinates and optional pressure.
    """
    client = ctx.request_context.lifespan_context.client
    try:
        points = [StrokePoint(x=p.x, y=p.y, pressure=p.pressure) for p in request.points]
        result = await client.sculpting.perform_stroke(PerformStrokeRequest(
            points=points,
            brush_name=request.brush_name,
            brush_size=request.brush_size,
            brush_intensity=request.brush_intensity,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to perform stroke: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_list_brushes(search: Optional[str] = None, ctx: Context = None) -> dict:
    """List available sculpting brushes, optionally filtered by substring."""
    client = ctx.request_context.lifespan_context.client
    try:
        brushes = await client.sculpting.list_brushes(search=search)
        return {"brushes": brushes, "count": len(brushes)}
    except Exception as e:
        logger.error(f"Failed to list brushes: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_enable_symmetry(axis: str, ctx: Context) -> dict:
    """Enable symmetry on specified axis (x, y, or z)."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.sculpting.enable_symmetry(axis)
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to enable symmetry: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_disable_symmetry(ctx: Context) -> dict:
    """Disable symmetry."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.sculpting.disable_symmetry()
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to disable symmetry: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Mesh Tools
# =============================================================================

@register_tool
async def zbrush_get_mesh_info(request: ZBrushGetMeshInfoRequest, ctx: Context) -> dict:
    """Get detailed information about mesh geometry.
    
    Returns polygon count, vertex count, subdivision levels, and geometry stats.
    """
    client = ctx.request_context.lifespan_context.client
    try:
        info = await client.mesh.get_mesh_info(GetMeshInfoRequest(
            subtool_index=request.subtool_index,
            include_geometry_stats=request.include_geometry_stats,
        ))
        return {
            "poly_count": info.poly_count,
            "polygon_count": info.poly_count,
            "vertex_count": info.vertex_count,
            "subdivision_level": info.subdivision_level,
            "current_subdiv": info.subdivision_level,
            "max_subdivision_level": info.max_subdivision_level,
            "subdivision_levels": info.max_subdivision_level,
            "is_polymesh": info.is_polymesh,
            "is_watertight": info.is_watertight,
            "bounds": info.bounds,
            "uv_bounds": info.uv_bounds,
            "udim_tiles": info.udim_tiles,
            "surface_area": info.surface_area,
            "volume": info.volume,
        }
    except Exception as e:
        logger.error(f"Failed to get mesh info: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_subdivide(request: ZBrushSubdivideRequest, ctx: Context) -> dict:
    """Subdivide the mesh to add detail."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.subdivide(SubdivideRequest(
            subtool_index=request.subtool_index,
            levels=request.levels,
            smooth=request.smooth,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to subdivide: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_decimate(request: ZBrushDecimateRequest, ctx: Context) -> dict:
    """Reduce polygon count while preserving detail."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.decimate(DecimateRequest(
            subtool_index=request.subtool_index,
            target_percentage=request.target_percentage,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to decimate: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_dynamesh(request: ZBrushDynameshRequest, ctx: Context) -> dict:
    """Apply Dynamesh to create uniform topology."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.dynamesh(DynameshRequest(
            subtool_index=request.subtool_index,
            resolution=request.resolution,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to apply dynamesh: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_zremesher(request: ZBrushZRemesherRequest, ctx: Context) -> dict:
    """Apply ZRemesher for clean quad topology."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.zremesher(ZRemesherRequest(
            subtool_index=request.subtool_index,
            target_poly_count=request.target_poly_count,
            adaptive=request.adaptive,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to apply zremesher: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_mirror(axis: str, merge: bool, ctx: Context) -> dict:
    """Mirror the mesh on specified axis."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.mirror(axis=axis, merge=merge)
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to mirror: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_close_holes(ctx: Context) -> dict:
    """Close holes in the mesh to make it watertight."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.mesh.close_holes()
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to close holes: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Masking Tools
# =============================================================================

@register_tool
async def zbrush_mask_all(request: ZBrushMaskAllRequest, ctx: Context) -> dict:
    """Mask the entire mesh."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.masking.mask_all(MaskAllRequest(
            subtool_index=request.subtool_index,
            intensity=request.intensity,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to mask all: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_clear_mask(request: ZBrushClearMaskRequest, ctx: Context) -> dict:
    """Clear all masking from the mesh."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.masking.clear_mask(ClearMaskRequest(
            subtool_index=request.subtool_index,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to clear mask: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_invert_mask(request: ZBrushInvertMaskRequest, ctx: Context) -> dict:
    """Invert the current mask."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.masking.invert_mask(InvertMaskRequest(
            subtool_index=request.subtool_index,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to invert mask: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_mask_by_feature(request: ZBrushMaskByFeatureRequest, ctx: Context) -> dict:
    """Mask by geometric feature (cavity, peaks, border, polygroups)."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.masking.mask_by_feature(MaskByFeatureRequest(
            subtool_index=request.subtool_index,
            feature=request.feature,
            intensity=request.intensity,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to mask by feature: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_blur_mask(request: ZBrushBlurMaskRequest, ctx: Context) -> dict:
    """Blur/soften the mask edges."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.masking.blur_mask(BlurMaskRequest(
            subtool_index=request.subtool_index,
            iterations=request.iterations,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to blur mask: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Material Tools
# =============================================================================

@register_tool
async def zbrush_apply_material(request: ZBrushApplyMaterialRequest, ctx: Context) -> dict:
    """Apply a material to a subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.material.apply_material(ApplyMaterialRequest(
            material_name=request.material_name,
            subtool_index=request.subtool_index,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to apply material: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_fill_color(request: ZBrushFillColorRequest, ctx: Context) -> dict:
    """Fill subtool with polypaint color."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.material.fill_color(FillColorRequest(
            color=Color(r=request.color.r, g=request.color.g, b=request.color.b),
            subtool_index=request.subtool_index,
            fill_mode=request.fill_mode,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to fill color: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_generate_map(request: ZBrushGenerateMapRequest, ctx: Context) -> dict:
    """Generate a normal or displacement map in ZBrush. Use Multi Map Exporter to write maps to disk."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.material.generate_map(GenerateMapRequest(
            map_type=MapType(request.map_type),
            subtool_index=request.subtool_index,
            resolution=request.resolution,
        ))
        return {
            "success": result.success,
            "map_type": result.map_type.value,
            "filepath": result.filepath,
            "resolution": result.resolution,
        }
    except Exception as e:
        logger.error(f"Failed to generate map: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_list_materials(search: Optional[str] = None, ctx: Context = None) -> dict:
    """List available materials, optionally filtered by substring."""
    client = ctx.request_context.lifespan_context.client
    try:
        materials = await client.material.list_materials(search=search)
        return {"materials": materials, "count": len(materials)}
    except Exception as e:
        logger.error(f"Failed to list materials: {e}")
        return {"error": str(e)}


# =============================================================================
# Render/Export Tools
# =============================================================================

@register_tool
async def zbrush_render_bpr(request: ZBrushRenderBPRRequest, ctx: Context) -> dict:
    """Perform Best Preview Render (BPR)."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.render.render_bpr(RenderBPRRequest(
            subsample=request.subsample,
            shadows=request.shadows,
            ao=request.ao,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to render BPR: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_export_viewport(request: ZBrushExportViewportRequest, ctx: Context) -> dict:
    """Export the viewport as an image file."""
    client = ctx.request_context.lifespan_context.client
    try:
        format_map = {
            "png": ImageFormat.PNG,
            "psd": ImageFormat.PSD,
            "jpg": ImageFormat.JPG,
            "bmp": ImageFormat.BMP,
            "tif": ImageFormat.TIF,
        }
        result = await client.render.export_viewport(ExportViewportRequest(
            filepath=request.filepath,
            format=format_map[request.format],
            render_bpr=request.render_bpr,
        ))
        return {
            "success": result.success,
            "width": result.width,
            "height": result.height,
            "filepath": result.filepath,
        }
    except Exception as e:
        logger.error(f"Failed to export viewport: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_see_viewport(request: ZBrushCaptureViewportRequest, ctx: Context) -> Image:
    """Capture the current ZBrush viewport for visual feedback.
    
    Returns an image that can be viewed by multimodal AI models to understand
    the current state of the 3D model and provide feedback.
    
    Use this tool to:
    - Check the result of sculpting operations
    - Verify mesh changes
    - Get visual feedback before making decisions
    """
    client = ctx.request_context.lifespan_context.client
    try:
        if request.crop:
            left, top, right, bottom = request.crop
            if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
                raise ValueError("Invalid normalized crop")
        image_bytes = await client.render.capture_viewport(
            max_size=4096 if request.crop else request.max_size,
            render_bpr=request.render_bpr,
        )
        if request.crop:
            import io
            from PIL import Image as PILImage
            with PILImage.open(io.BytesIO(image_bytes)) as source:
                w, h = source.size
                box = (int(left*w), int(top*h), min(w, max(int(left*w)+1, round(right*w))),
                       min(h, max(int(top*h)+1, round(bottom*h))))
                region = source.crop(box)
                region.thumbnail((request.max_size, request.max_size))
                output = io.BytesIO()
                region.save(output, "PNG")
                image_bytes = output.getvalue()
        return Image(data=image_bytes, format="png")
    except Exception as e:
        logger.error(f"Failed to capture viewport: {e}")
        raise RuntimeError(f"Failed to capture viewport: {e}")


_dialog_lock = asyncio.Lock()


def _exclusive_export(fn):
    """Only one watcher may submit dialogs for this MCP server at a time."""
    @wraps(fn)
    async def wrapped(*args, **kwargs):
        async with _dialog_lock:
            return await fn(*args, **kwargs)
    return wrapped


@register_tool
@_exclusive_export
async def zbrush_export_mesh(request: ZBrushExportMeshRequest, ctx: Context) -> dict:
    """Export OBJ, FBX or binary STL. STL uses OBJ coordinates without 3D Print Hub scaling."""
    return await _export_one_mesh(request, ctx.request_context.lifespan_context.client)


async def _export_one_mesh(request: ZBrushExportMeshRequest, client: ZBrushClient) -> dict:
    """Called under the dialog lock by both single and batch exports."""
    stop_event = threading.Event()
    dialog_stats: dict = {}
    watcher_thread: Optional[threading.Thread] = None
    try:
        format_map = {
            "obj": ExportFormat.OBJ,
            "fbx": ExportFormat.FBX,
            "stl": ExportFormat.STL,
        }
        if not request.overwrite and os.path.exists(request.filepath):
            return {"success": False, "error": "Destination exists. Set overwrite=true to replace it."}
        if request.format == "fbx":
            info = await client.get_info()
            zbrush_pid = info.pid or 0
            if not zbrush_pid:
                raise RuntimeError("FBX export requires the ZBrush process ID")
            watcher_thread = threading.Thread(
                target=auto_fill_zbrush_save_dialog,
                args=(zbrush_pid, os.path.abspath(request.filepath), request.overwrite, stop_event, dialog_stats),
                kwargs={"kind": "fbx"},
                daemon=True,
            )
            watcher_thread.start()

        result = await client.render.export_mesh(ExportMeshRequest(
            filepath=os.path.abspath(request.filepath),
            format=format_map[request.format],
            subtool_index=request.subtool_index,
            subdiv_level=request.subdiv_level,
            export_all=request.export_all,
            overwrite=request.overwrite,
        ))
        out = {"success": result.success, "message": result.message, **(result.data or {})}
        if dialog_stats.get("save_dialogs_handled") or dialog_stats.get("overwrite_dialogs_handled"):
            out["dialog_stats"] = dialog_stats
        return out
    except Exception as e:
        logger.error(f"Failed to export mesh: {e}")
        return {"success": False, "error": str(e), "dialog_stats": dialog_stats}
    finally:
        stop_event.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=2.0)


# =============================================================================
# Timeline Tools
# =============================================================================

@register_tool
async def zbrush_get_timeline_info(ctx: Context) -> dict:
    """Get timeline position, duration and recording/playback rates. Legacy current_frame is a percentage."""
    client = ctx.request_context.lifespan_context.client
    try:
        info = await client.timeline.get_timeline_info()
        return {
            "normalized_time": info.normalized_time,
            "position_percent": info.current_frame,
            "current_frame": info.current_frame,
            "frame_unit": "percent",
            "total_frames": info.total_frames,
            "keyframe_count": info.keyframe_count,
            "fps": info.fps,
            "recording_fps": info.recording_fps,
            "playback_fps": info.playback_fps,
            "duration_seconds": info.duration_seconds,
        }
    except Exception as e:
        logger.error(f"Failed to get timeline info: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_frame(request: ZBrushSetFrameRequest, ctx: Context) -> dict:
    """Set the timeline position as a percentage from 0 to 100."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.timeline.set_frame(SetTimelineFrameRequest(
            frame=request.frame,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to set frame: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_create_keyframe(request: ZBrushCreateKeyframeRequest, ctx: Context) -> dict:
    """Create a keyframe at the current or specified timeline percentage."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.timeline.create_keyframe(CreateKeyframeRequest(
            frame=request.frame,
            subtool_index=request.subtool_index,
        ))
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to create keyframe: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_render_turntable(request: ZBrushRenderTurntableRequest, ctx: Context) -> dict:
    """Render a turntable animation sequence."""
    client = ctx.request_context.lifespan_context.client
    try:
        format_map = {"png": ImageFormat.PNG, "jpg": ImageFormat.JPG}
        result = await client.timeline.render_turntable(RenderTurntableRequest(
            output_dir=request.output_dir,
            frames=request.frames,
            format=format_map[request.format],
            render_bpr=request.render_bpr,
        ))
        return {"success": result.success, "message": result.message, "data": result.data}
    except Exception as e:
        logger.error(f"Failed to render turntable: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Batch Tools
# =============================================================================

@register_tool
async def zbrush_batch_decimate(request: ZBrushBatchDecimateRequest, ctx: Context) -> dict:
    """Decimate multiple subtools at once."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.batch.batch_decimate(BatchDecimateRequest(
            subtool_indices=request.subtool_indices,
            target_percentage=request.target_percentage,
            skip_hidden=request.skip_hidden,
        ))
        return {
            "total": result.total,
            "succeeded": result.succeeded,
            "failed": result.failed,
            "results": result.results,
        }
    except Exception as e:
        logger.error(f"Failed to batch decimate: {e}")
        return {"error": str(e)}


async def _export_fbx_batch(request: ZBrushBatchExportRequest, client: ZBrushClient) -> dict:
    """Each native FBX export opens a separate save dialog, even in a batch."""
    if any(c in request.name_prefix for c in "/\\:"):
        raise ValueError("name_prefix must be a filename prefix")
    scene = await client.subtool.list_subtools(ListSubtoolsRequest(include_hidden=True))
    items = {item.index: item for item in scene.subtools}
    indices = list(items) if request.subtool_indices is None else request.subtool_indices
    if len(set(indices)) != len(indices) or any(i not in items for i in indices):
        raise ValueError("Batch indices must be unique and identify existing subtools")
    if request.skip_hidden:
        indices = [i for i in indices if items[i].visible]
    used = set()
    results = []
    for index in indices:
        item = items[index]
        name = "".join(c if c.isalnum() or c in "-_." else "_" for c in item.name)
        stem = request.name_prefix + name or f"subtool_{index}"
        filename = stem + ".fbx"
        suffix = 2
        while filename.casefold() in used:
            filename = f"{stem}_{suffix}.fbx"
            suffix += 1
        used.add(filename.casefold())
        export = ZBrushExportMeshRequest(
            filepath=os.path.join(request.output_dir, filename), format="fbx",
            subtool_index=index, subdiv_level=request.subdiv_level, overwrite=request.overwrite,
        )
        result = await _export_one_mesh(export, client)
        results.append({"index": index, "name": item.name, **result})
        if not result["success"]:
            # Do not let a subsequent watcher submit a dialog from the failed call.
            break
    succeeded = sum(row["success"] for row in results)
    remaining = indices[len(results):]
    return {"total": len(indices), "succeeded": succeeded, "failed": len(results) - succeeded,
            "results": results, "stopped_early": bool(remaining), "not_attempted": remaining}


@register_tool
@_exclusive_export
async def zbrush_batch_export(request: ZBrushBatchExportRequest, ctx: Context) -> dict:
    """Export multiple subtools. Binary STL uses OBJ coordinates without print scaling."""
    client = ctx.request_context.lifespan_context.client
    try:
        if request.format == "fbx":
            return await _export_fbx_batch(request, client)
        format_map = {
            "obj": ExportFormat.OBJ,
            "fbx": ExportFormat.FBX,
            "stl": ExportFormat.STL,
        }
        result = await client.batch.batch_export(BatchExportRequest(
            output_dir=request.output_dir,
            format=format_map[request.format],
            subtool_indices=request.subtool_indices,
            skip_hidden=request.skip_hidden,
            name_prefix=request.name_prefix,
            overwrite=request.overwrite,
            subdiv_level=request.subdiv_level,
        ))
        return {
            "total": result.total,
            "succeeded": result.succeeded,
            "failed": result.failed,
            "results": result.results,
        }
    except Exception as e:
        logger.error(f"Failed to batch export: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_batch_subdivide(request: ZBrushBatchSubdivideRequest, ctx: Context) -> dict:
    """Subdivide multiple subtools at once."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.batch.batch_subdivide(BatchSubdivideRequest(
            subtool_indices=request.subtool_indices,
            levels=request.levels,
            skip_hidden=request.skip_hidden,
        ))
        return {
            "total": result.total,
            "succeeded": result.succeeded,
            "failed": result.failed,
            "results": result.results,
        }
    except Exception as e:
        logger.error(f"Failed to batch subdivide: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_batch_apply_material(request: ZBrushBatchApplyMaterialRequest, ctx: Context) -> dict:
    """Apply material to multiple subtools at once."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.batch.batch_apply_material(BatchApplyMaterialRequest(
            material_name=request.material_name,
            subtool_indices=request.subtool_indices,
            skip_hidden=request.skip_hidden,
        ))
        return {
            "total": result.total,
            "succeeded": result.succeeded,
            "failed": result.failed,
            "results": result.results,
        }
    except Exception as e:
        logger.error(f"Failed to batch apply material: {e}")
        return {"error": str(e)}


# =============================================================================
# Low-Level Tools
# =============================================================================

@register_tool
async def zbrush_press_button(ui_path: str, ctx: Context) -> dict:
    """Press a ZBrush UI button/command directly.
    
    This is a low-level tool for advanced users. Use UI paths like:
    - "Tool:SubTool:Duplicate"
    - "Document:Export"
    - "Render:BPR"
    """
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.press(ui_path)
        if result.get("status") == "error":
            return {"success": False, "error": result.get("message", "Unknown error")}
        return {"success": True, "result": result.get("result", result)}
    except Exception as e:
        logger.error(f"Failed to press button: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_ui_value(ui_path: str, ctx: Context) -> dict:
    """Get a ZBrush UI slider/value."""
    client = ctx.request_context.lifespan_context.client
    try:
        value = await client.get_value(ui_path)
        return {"path": ui_path, "value": value}
    except Exception as e:
        logger.error(f"Failed to get UI value: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_ui_value(ui_path: str, value: float, ctx: Context) -> dict:
    """Set a ZBrush UI slider/value."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.set_value(ui_path, value)
        if result.get("status") == "error":
            return {"success": False, "error": result.get("message", "Unknown error")}
        return {"success": True, "result": result.get("result", result)}
    except Exception as e:
        logger.error(f"Failed to set UI value: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_ui_info(ui_path: str, ctx: Context) -> dict:
    """Inspect a ZBrush UI item (existence, title, value, min, max, enabled state)."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("get_ui_info", {"path": ui_path})
        if resp.get("status") == "error":
            return {"error": resp.get("message", "Unknown error")}
        return resp.get("result", {})
    except Exception as e:
        logger.error(f"Failed to get UI info: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_subdiv(
    level: int,
    subtool_index: Optional[int] = None,
    ctx: Context = None,
) -> dict:
    """Set subdivision level on the active or specified subtool (1=lowest, -1=highest)."""
    client = ctx.request_context.lifespan_context.client
    try:
        if level != -1 and level < 1:
            raise ValueError("Use -1 for highest level or a positive subdivision level")
        resp = await client.execute_raw(
            "set_subdiv",
            {"level": level, "subtool_index": subtool_index},
        )
        if resp.get("status") == "error":
            return {"success": False, "error": resp.get("message", "Unknown error")}
        return {"success": True, **resp.get("result", {})}
    except Exception as e:
        logger.error(f"Failed to set subdiv: {e}")
        return {"success": False, "error": str(e)}


async def zbrush_execute_python(
    code: str,
    return_expression: Optional[str] = None,
    timeout: float = 60.0,
    ctx: Context = None,
) -> dict:
    """Execute Python code on ZBrush's main thread with access to `zbc` and `zbu`."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw(
            "execute_python",
            {"code": code, "return_expression": return_expression},
            timeout=timeout,
        )
        if resp.get("status") == "error":
            return {"executed": False, "error": resp.get("message", "Unknown error")}
        return resp.get("result", {})
    except Exception as e:
        logger.error(f"Failed to execute Python in ZBrush: {e}")
        return {"executed": False, "error": str(e)}


if os.getenv("ZBRUSH_MCP_ALLOW_PYTHON") == "1":
    register_tool(zbrush_execute_python)


_UDIM_FILENAME_RE = re.compile(r"^(.*?)([._])(1\d{3})(\.[^.]+)$")


def _collect_exported_files(out_dir: str, before_snapshot: dict) -> List[dict]:
    """Return sorted metadata dicts for non-empty files added or modified in out_dir."""
    exported_files: List[dict] = []
    if out_dir and os.path.isdir(out_dir):
        for entry in sorted(os.scandir(out_dir), key=lambda e: e.name):
            if entry.is_file() and entry.name.lower().endswith((
                ".exr", ".tif", ".tiff", ".png", ".psd", ".jpg", ".jpeg", ".bmp",
                ".tga", ".obj", ".mtl", ".fbx", ".ma", ".map", ".hdr", ".goz"
            )):
                st = entry.stat()
                prev_meta = before_snapshot.get(entry.name)
                if st.st_size and (prev_meta is None or (st.st_mtime_ns, st.st_size) != prev_meta):
                    exported_files.append({
                        "name": entry.name,
                        "path": entry.path,
                        "size": st.st_size,
                    })
    return exported_files


def _detect_udim_patterns(exported_files: List[dict]) -> List[str]:
    """Extract deduplicated <UDIM> file path patterns from exported UDIM tile paths."""
    patterns: List[str] = []
    seen = set()
    for item in exported_files:
        path = item.get("path", "")
        match = _UDIM_FILENAME_RE.match(path)
        if match:
            pattern = f"{match.group(1)}{match.group(2)}<UDIM>{match.group(4)}"
            if pattern not in seen:
                seen.add(pattern)
                patterns.append(pattern)
    return sorted(patterns)


@register_tool
@_exclusive_export
async def zbrush_multi_map_export(
    output_filepath: str,
    subtool_index: Optional[int] = None,
    overwrite: bool = False,
    timeout: float = 150.0,
    ctx: Context = None,
) -> dict:
    """Run Multi Map Exporter in a dedicated output folder and auto-confirm dialogs and completion notes.

    Returns exported files and detected <UDIM> path patterns (even if the ZBrush command times out
    after writing files). Default timeout is 150s so results return within typical MCP transport limits.
    """
    client = ctx.request_context.lifespan_context.client
    output_filepath = os.path.abspath(output_filepath)
    out_dir = os.path.dirname(output_filepath)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    stop_event = threading.Event()
    dialog_stats: dict = {}
    before_snapshot: dict = {}
    watcher_thread: Optional[threading.Thread] = None

    try:
        info = await client.get_info()
        zbrush_pid = info.pid or 0
        if not zbrush_pid:
            return {"success": False, "error": "ZBrush bridge did not report PID; reload mcp_bridge.py in ZBrush."}

        if out_dir and os.path.isdir(out_dir):
            for entry in os.scandir(out_dir):
                if entry.is_file():
                    st = entry.stat()
                    before_snapshot[entry.name] = (st.st_mtime_ns, st.st_size)

        watcher_thread = threading.Thread(
            target=auto_fill_zbrush_save_dialog,
            args=(zbrush_pid, output_filepath, overwrite, stop_event, dialog_stats),
            kwargs={"before_snapshot": before_snapshot, "dismiss_completion_note": True},
            daemon=True,
        )
        watcher_thread.start()

        press_resp = await client.execute_raw(
            "multi_map_export",
            {"subtool_index": subtool_index},
            timeout=timeout,
        )
        if press_resp.get("status") == "error":
            exported_files = _collect_exported_files(out_dir, before_snapshot)
            return {
                "success": False,
                "error": press_resp.get("message", "Multi Map Exporter failed"),
                "output_dir": out_dir,
                "exported_files": exported_files,
                "udim_patterns": _detect_udim_patterns(exported_files),
                "dialog_stats": dialog_stats,
            }

        exported_files = _collect_exported_files(out_dir, before_snapshot)
        udim_patterns = _detect_udim_patterns(exported_files)

        return {
            "success": bool(exported_files),
            **({} if exported_files else {"error": "No new or modified output files detected"}),
            "output_dir": out_dir,
            "exported_files": exported_files,
            "udim_patterns": udim_patterns,
            "dialog_stats": dialog_stats,
        }
    except Exception as e:
        logger.error(f"Multi Map Exporter failed: {e}")
        exported_files = _collect_exported_files(out_dir, before_snapshot)
        udim_patterns = _detect_udim_patterns(exported_files)
        result = {
            "success": False,
            "error": str(e),
            "output_dir": out_dir,
            "exported_files": exported_files,
            "udim_patterns": udim_patterns,
            "dialog_stats": dialog_stats,
        }
        if exported_files:
            result["hint"] = (
                "Output files were written before the command failed or timed out; "
                "ZBrush may still have an open completion note or modal dialog."
            )
        return result
    finally:
        stop_event.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=2.0)


@register_tool
async def zbrush_undo(steps: Annotated[int, Field(ge=1, le=50)] = 1, ctx: Context = None) -> dict:
    """Undo recent tool actions (1-50 steps)."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("undo", {"steps": steps})
        if resp.get("status") == "error":
            return {"success": False, "error": resp.get("message", "Unknown error")}
        return {"success": True, **resp.get("result", {})}
    except Exception as e:
        logger.error(f"Failed to undo: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_redo(steps: Annotated[int, Field(ge=1, le=50)] = 1, ctx: Context = None) -> dict:
    """Redo undone tool actions (1-50 steps)."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("redo", {"steps": steps})
        if resp.get("status") == "error":
            return {"success": False, "error": resp.get("message", "Unknown error")}
        return {"success": True, **resp.get("result", {})}
    except Exception as e:
        logger.error(f"Failed to redo: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_fit_to_view(ctx: Context = None) -> dict:
    """Frame the active subtool in the ZBrush viewport."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.transform.fit_to_view()
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to fit to view: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_set_camera_view(
    view: Literal["front", "back", "left", "right", "top", "bottom", "three_quarter"],
    fit: bool = True,
    ctx: Context = None,
) -> dict:
    """Snap the viewport camera/model to a standard orthographic or 3/4 view."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("set_camera_view", {"view": view, "fit": fit})
        if resp.get("status") == "error":
            return {"success": False, "error": resp.get("message", "Unknown error")}
        return {"success": True, **resp.get("result", {})}
    except Exception as e:
        logger.error(f"Failed to set camera view: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_active_subtool(ctx: Context = None) -> dict:
    """Get details for the currently active subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("get_active_subtool")
        if resp.get("status") == "error":
            return {"error": resp.get("message", "Unknown error")}
        return resp.get("result", {})
    except Exception as e:
        logger.error(f"Failed to get active subtool: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_show_all_subtools(ctx: Context = None) -> dict:
    """Make all subtools visible."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.show_all()
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to show all subtools: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_solo_subtool(index: Optional[int] = None, ctx: Context = None) -> dict:
    """Enable Solo mode for the active or specified subtool."""
    client = ctx.request_context.lifespan_context.client
    try:
        result = await client.subtool.solo(index=index)
        return {"success": result.success, "message": result.message}
    except Exception as e:
        logger.error(f"Failed to solo subtool: {e}")
        return {"success": False, "error": str(e)}


@register_tool
async def zbrush_get_mme_settings(ctx: Context = None) -> dict:
    """Read current Multi Map Exporter toggles and Displacement/Normal map options."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("get_mme_settings")
        if resp.get("status") == "error":
            return {"error": resp.get("message", "Unknown error")}
        return resp.get("result", {})
    except Exception as e:
        logger.error(f"Failed to get MME settings: {e}")
        return {"error": str(e)}


@register_tool
async def zbrush_set_mme_settings(settings: dict, ctx: Context = None) -> dict:
    """Update Multi Map Exporter settings (e.g. displacement, map_size, disp_32bit, disp_exr)."""
    client = ctx.request_context.lifespan_context.client
    try:
        resp = await client.execute_raw("set_mme_settings", {"settings": settings})
        if resp.get("status") == "error":
            return {"success": False, "error": resp.get("message", "Unknown error")}
        return {"success": True, "settings": resp.get("result", {})}
    except Exception as e:
        logger.error(f"Failed to set MME settings: {e}")
        return {"success": False, "error": str(e)}


# =============================================================================
# Main
# =============================================================================

@register_tool
async def zbrush_get_operation_history() -> dict:
    """Last 100 MCP calls in this process, without arguments. Status describes RPC, not scene state."""
    from statistics import median
    completed = {}
    for item in _history:
        if item["status"] == "returned":
            completed.setdefault(item["tool"], []).append(item["duration_ms"])
    return {"calls": list(_history), "observed_median_ms": {k:median(v) for k,v in completed.items()}}


@register_tool
async def zbrush_validate_batch(commands: List[BridgeStep], ctx: Context) -> dict:
    """Check allowed operations and signatures without executing. Does not check scene state."""
    # A previous bridge must never interpret validation as an edit.
    return await _geometry(ctx, "validate_batch", commands=[c.model_dump() for c in commands])


from src.zbrush_mcp.organize import register_organization
register_organization(register_tool, _geometry, zbrush_create_checkpoint)
from src.zbrush_mcp.studio import register_studio
register_studio(register_tool, _geometry, zbrush_get_info)
from src.zbrush_mcp.sessions import register_sessions
register_sessions(register_tool, _geometry)


def main():
    """Run the ZBrush MCP server."""
    logger.info("Starting ZBrush MCP server")
    mcp.run()


if __name__ == "__main__":
    main()
