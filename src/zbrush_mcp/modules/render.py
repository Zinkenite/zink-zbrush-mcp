"""Render and export operations module."""

import asyncio
import io
import os
import tempfile
from pathlib import Path
from typing import Optional

from ..models import (
    ExportFormat,
    ExportMeshRequest,
    ExportViewportRequest,
    ImageFormat,
    RenderBPRRequest,
    ViewportImageResponse,
    ZBrushResponse,
)
from .base import BaseModule
from .stl import convert_obj


def _resize_png_bytes(image_bytes: bytes, max_size: int) -> bytes:
    """Reject invalid captures and return a bounded PNG."""
    from PIL import Image

    if max_size <= 0:
        raise ValueError("max_size must be positive")
    with Image.open(io.BytesIO(image_bytes)) as img:
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.convert("RGBA").save(out, format="PNG")
        return out.getvalue()


class RenderModule(BaseModule):
    """Handles rendering and export operations."""
    
    async def render_bpr(self, request: RenderBPRRequest) -> ZBrushResponse:
        """Perform BPR (Best Preview Render).
        
        Args:
            request: Render parameters
            
        Returns:
            Response indicating success/failure
        """
        response = await self._send("render_bpr", {
            "subsample": request.subsample,
            "shadows": request.shadows,
            "ao": request.ao,
            "sss": request.sss,
        })
        result = self._check_response(response, "Render BPR")
        return ZBrushResponse(
            success=True,
            message="BPR render complete",
            data=result
        )
    
    async def export_viewport(self, request: ExportViewportRequest) -> ViewportImageResponse:
        """Export the viewport as an image.
        
        Args:
            request: Export parameters
            
        Returns:
            Export result with image info
        """
        path = os.path.abspath(request.filepath)
        formats = {"jpeg": "jpg", "tiff": "tif"}
        extension = os.path.splitext(path)[1].lower().lstrip(".")
        if formats.get(extension, extension) != request.format.value:
            raise ValueError("Viewport file extension must match the requested format")
        if request.max_size is not None and request.format != ImageFormat.PNG:
            raise ValueError("Viewport resizing requires PNG")
        before = os.stat(path) if os.path.isfile(path) else None
        response = await self._send("export_viewport", {
            "filepath": path,
            "render_bpr": request.render_bpr,
        })
        result = self._check_response(response, "Export viewport")
        after = os.stat(path)
        if not after.st_size or (before and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)):
            raise RuntimeError("Viewport export produced an empty or unchanged file")
        width, height = result.get("width", 0), result.get("height", 0)
        if request.max_size is not None:
            from PIL import Image

            with Image.open(path) as img:
                img.thumbnail((request.max_size, request.max_size), Image.Resampling.LANCZOS)
                width, height = img.size
                img.save(path, format="PNG")
        return ViewportImageResponse(
            success=True, width=width, height=height, filepath=path, format=request.format
        )

    async def capture_viewport(self, max_size: int = 800, render_bpr: bool = False) -> bytes:
        """Capture viewport and return PNG image bytes.
        
        This is the main method for vision model integration.
        Returns raw PNG bytes (resized to fit max_size when Pillow is available).
        
        Args:
            max_size: Maximum dimension for the image
            render_bpr: Whether to run a BPR render before capturing
            
        Returns:
            PNG image bytes
        """
        with tempfile.TemporaryDirectory(prefix="zbrush_viewport_") as temp_dir:
            temp_path = os.path.join(temp_dir, "capture.png")
            response = await self._send("capture_viewport", {
                "filepath": temp_path,
                "max_size": max_size,
                "render_bpr": render_bpr,
            })
            self._check_response(response, "Capture viewport")
            with open(temp_path, "rb") as f:
                return _resize_png_bytes(f.read(), max_size)

    async def export_mesh(self, request: ExportMeshRequest) -> ZBrushResponse:
        """Export mesh to file.
        
        Args:
            request: Export parameters
            
        Returns:
            Response indicating success/failure
        """
        destination = Path(request.filepath).absolute()
        if destination.suffix.lower() != "." + request.format.value:
            raise ValueError("Mesh filename extension must match the requested format")
        if request.export_all and request.format != ExportFormat.FBX:
            raise ValueError("Only FBX supports export_all. Use batch export for individual meshes.")
        if request.format == ExportFormat.STL:
            with tempfile.TemporaryDirectory(prefix="zbrush_stl_") as tmp:
                source = Path(tmp) / "mesh.obj"
                obj = await self.export_mesh(request.model_copy(update={
                    "format": ExportFormat.OBJ, "filepath": str(source), "overwrite": False,
                }))
                data = await asyncio.to_thread(convert_obj, source, destination, request.overwrite)
                data["subdiv_exported"] = (obj.data or {}).get("subdiv_exported")
                return ZBrushResponse(success=True, message=f"Mesh exported to {destination}", data=data)
        response = await self._send("export_mesh", {
            "filepath": request.filepath,
            "format": request.format.value,
            "subtool_index": request.subtool_index,
            "subdiv_level": request.subdiv_level,
            "export_all": request.export_all,
            "overwrite": request.overwrite,
            "include_polypaint": request.include_polypaint,
            "include_uvs": request.include_uvs,
        })
        result = self._check_response(response, "Export mesh")
        return ZBrushResponse(
            success=bool(result.get("exists", True)),
            message=f"Mesh exported to {request.filepath}",
            data=result
        )
    
    async def quick_save_image(self, filename: Optional[str] = None) -> ZBrushResponse:
        """Quick save the current canvas as image.
        
        Args:
            filename: Optional filename (auto-generated if None)
            
        Returns:
            Response with filepath
        """
        response = await self._send("quick_save_image", {
            "filename": filename,
        })
        result = self._check_response(response, "Quick save image")
        return ZBrushResponse(
            success=True,
            message=f"Image saved: {result.get('filepath', 'unknown')}",
            data=result
        )
    
    async def set_render_size(self, width: int, height: int) -> ZBrushResponse:
        """Set the render output size.
        
        Args:
            width: Render width
            height: Render height
            
        Returns:
            Response indicating success/failure
        """
        response = await self._send("set_render_size", {
            "width": width,
            "height": height,
        })
        self._check_response(response, "Set render size")
        return ZBrushResponse(
            success=True,
            message=f"Render size set to {width}x{height}"
        )
    
    async def set_render_settings(
        self,
        shadows: Optional[bool] = None,
        ao: Optional[bool] = None,
        sss: Optional[bool] = None,
        wax: Optional[bool] = None,
        materials: Optional[bool] = None,
    ) -> ZBrushResponse:
        """Configure render settings.
        
        Args:
            shadows: Enable shadows
            ao: Enable ambient occlusion
            sss: Enable subsurface scattering
            wax: Enable wax preview
            materials: Enable materials in render
            
        Returns:
            Response indicating success/failure
        """
        params = {}
        if shadows is not None:
            params["shadows"] = shadows
        if ao is not None:
            params["ao"] = ao
        if sss is not None:
            params["sss"] = sss
        if wax is not None:
            params["wax"] = wax
        if materials is not None:
            params["materials"] = materials
        
        response = await self._send("set_render_settings", params)
        self._check_response(response, "Set render settings")
        return ZBrushResponse(
            success=True,
            message="Render settings updated"
        )
    
    async def render_turntable_frame(
        self,
        angle: float,
        filepath: str,
        render_bpr: bool = True
    ) -> ZBrushResponse:
        """Render a single turntable frame at specified angle.
        
        Args:
            angle: Rotation angle in degrees
            filepath: Path to save the frame
            render_bpr: Whether to use BPR render
            
        Returns:
            Response indicating success/failure
        """
        response = await self._send("render_turntable_frame", {
            "angle": angle,
            "filepath": filepath,
            "render_bpr": render_bpr,
        })
        self._check_response(response, "Render turntable frame")
        return ZBrushResponse(
            success=True,
            message=f"Frame rendered at {angle} degrees"
        )
    
    async def export_depth_map(self, filepath: str, subtool_index: Optional[int] = None) -> ZBrushResponse:
        """Export depth map.
        
        Args:
            filepath: Path to save the depth map
            subtool_index: Subtool to export (None=current)
            
        Returns:
            Response indicating success/failure
        """
        response = await self._send("export_depth_map", {
            "filepath": filepath,
            "subtool_index": subtool_index,
        })
        self._check_response(response, "Export depth map")
        return ZBrushResponse(
            success=True,
            message=f"Depth map exported to {filepath}"
        )
