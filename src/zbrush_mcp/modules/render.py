"""Render and export operations module."""

import io
import os
import tempfile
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


def _resize_png_bytes(image_bytes: bytes, max_size: int) -> bytes:
    """Resize PNG bytes down to fit within (max_size, max_size) if Pillow is available."""
    if max_size <= 0:
        return image_bytes
    try:
        from PIL import Image as PILImage
    except ImportError:
        return image_bytes

    try:
        with PILImage.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            if w <= max_size and h <= max_size:
                return image_bytes
            img.thumbnail((max_size, max_size), PILImage.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return image_bytes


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
        response = await self._send("export_viewport", {
            "filepath": request.filepath,
            "format": request.format.value,
            "render_bpr": request.render_bpr,
            "max_size": request.max_size,
        })
        result = self._check_response(response, "Export viewport")
        return ViewportImageResponse(
            success=True,
            width=result.get("width", 0),
            height=result.get("height", 0),
            filepath=request.filepath,
            format=request.format,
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
        temp_dir = tempfile.gettempdir()
        temp_path = os.path.join(temp_dir, f"zbrush_viewport_{os.getpid()}.png")
        
        try:
            response = await self._send("capture_viewport", {
                "filepath": temp_path,
                "format": "png",
                "max_size": max_size,
                "render_bpr": render_bpr,
            })
            self._check_response(response, "Capture viewport")
            
            if not os.path.exists(temp_path):
                raise RuntimeError("Viewport capture file was not created")
            
            with open(temp_path, "rb") as f:
                image_bytes = f.read()
            
            return _resize_png_bytes(image_bytes, max_size)
            
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
    
    async def export_mesh(self, request: ExportMeshRequest) -> ZBrushResponse:
        """Export mesh to file.
        
        Args:
            request: Export parameters
            
        Returns:
            Response indicating success/failure
        """
        response = await self._send("export_mesh", {
            "filepath": request.filepath,
            "format": request.format.value,
            "subtool_index": request.subtool_index,
            "subdiv_level": request.subdiv_level,
            "export_all": request.export_all,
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
