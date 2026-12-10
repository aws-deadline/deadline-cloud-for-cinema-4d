# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
from __future__ import annotations

import os
import traceback
from collections.abc import Callable
from typing import Any

# The Cinema4D Adaptor adds the `deadline` namespace directory to PYTHONPATH,
# so that importing just the cinema4d_adaptor should work.
try:
    from cinema4d_adaptor.Cinema4DClient import ocio_bake, tile_rendering  # type: ignore[import]
except (ImportError, ModuleNotFoundError):
    from deadline.cinema4d_adaptor.Cinema4DClient import (  # type: ignore[import]
        ocio_bake,
        tile_rendering,
    )

try:
    import c4d  # type: ignore
    import maxon
    from c4d import bitmaps
except ImportError:  # pragma: no cover
    raise OSError("Could not find the Cinema4D module. Are you running this inside of Cinema4D?")

_RENDERRESULT = {
    c4d.RENDERRESULT_OK: "Function was successful.",
    c4d.RENDERRESULT_OUTOFMEMORY: "Not enough memory.",
    c4d.RENDERRESULT_ASSETMISSING: "Assets (textures etc.) are missing.",
    c4d.RENDERRESULT_SAVINGFAILED: "Failed to save.",
    c4d.RENDERRESULT_USERBREAK: "User stopped the processing.",
    c4d.RENDERRESULT_GICACHEMISSING: "GI cache is missing.",
    c4d.RENDERRESULT_NOMACHINE: "Machine was not found. (Team Rendering only)",
    c4d.RENDERRESULT_PROJECTNOTFOUND: "Project was not found.",
    c4d.RENDERRESULT_ERRORLOADINGPROJECT: "There was an error while loading the project.",
    c4d.RENDERRESULT_NOOUTPUTSPECIFIED: "Output was not specified.",
}

USE_CACHED_TEXT_KEY = "use_cached_text"
FRAME_KEY = "frame"
OUTPUT_PATH_KEY = "output_path"
MULTIPASS_PATH_KEY = "multi_pass_path"
SCENE_FILE_KEY = "scene_file"
START_RENDER_KEY = "start_render"
ASSEMBLE_TILES_KEY = "assemble_tiles"
TAKE_KEY = "take"
REDSHIFT_TEXTURE_DATA_TYPE = 1036765
MOTION_TRACKER_FOOTAGE_PARAMETER = 10500


def progress_callback(progress_percent, progress_type_int):
    """Function passed in RenderDocument. It will be called automatically by Cinema 4D with the current render progress.

    Args:
        progress (float): The percent of the progress for the current step
        progress_type (c4d.RENDERPROGRESSTYPE): The Main part of the current rendering step
    """
    progress_type_map = {
        c4d.RENDERPROGRESSTYPE_BEFORERENDERING: "before rendering",
        c4d.RENDERPROGRESSTYPE_DURINGRENDERING: "during rendering",
        c4d.RENDERPROGRESSTYPE_AFTERRENDERING: "after rendering",
        c4d.RENDERPROGRESSTYPE_GLOBALILLUMINATION: "global illumination",
        c4d.RENDERPROGRESSTYPE_QUICK_PREVIEW: "quick preview",
        c4d.RENDERPROGRESSTYPE_AMBIENTOCCLUSION: "ambient occlusion",
    }
    if progress_type_int in progress_type_map:
        progress_type_text = progress_type_map[progress_type_int]
    else:
        progress_type_text = f"Unknown progress type ({progress_type_int})"

    print(f"Progress update ({progress_type_text}): {min(progress_percent * 100.0, 100.0)}%")

    if progress_type_int == c4d.RENDERPROGRESSTYPE_DURINGRENDERING:
        print(f"ALF_PROGRESS {min(progress_percent * 100, 100):g}")


class Cinema4DHandler:
    action_dict: dict[str, Callable[[dict[str, Any]], None]]
    render_kwargs: dict[str, Any]
    map_path: Callable[[str], str]

    C4D_FONT_INDEX = c4d.DescID(
        c4d.DescLevel(c4d.PRIM_TEXT_FONT, c4d.FONTCHOOSER_DATA, c4d.OBJECT_SPLINETEXT)
    )

    def __init__(
        self,
        map_path: Callable[[str], str],
    ) -> None:
        """
        Constructor for the c4dpy handler. Initializes action_dict and render variables
        """
        self.action_dict = {
            SCENE_FILE_KEY: self.set_scene_file,
            TAKE_KEY: self.set_take,
            FRAME_KEY: self.set_frame,
            START_RENDER_KEY: self.start_render,
            ASSEMBLE_TILES_KEY: self.assemble_tiles,
            OUTPUT_PATH_KEY: self.output_path,
            MULTIPASS_PATH_KEY: self.multi_pass_path,
            USE_CACHED_TEXT_KEY: self.use_cached_text,
        }
        self.render_kwargs = {}
        self.take = "Main"
        self.map_path = map_path
        self.has_unmapped_pyro = False
        self.cached_text_was_used_in_previous_frame = False

    def _remap_assets(self) -> None:
        """
        Asset references in the .c4d files are not automatically re-mapped if they are
        absolute paths. This function remaps the asset references to the new paths.
        """
        asset_list: list[dict[str, Any]] = []
        c4d.documents.GetAllAssetsNew(
            self.doc, allowDialogs=False, lastPath="", assetList=asset_list
        )
        for asset in asset_list:
            owner = asset.get("owner")
            param_id = asset.get("paramId")
            filename = asset.get("filename")
            node_space = asset.get("nodeSpace")
            node_path = asset.get("nodePath")
            if not (owner and param_id and filename):
                # unrelated asset, e.g. the main scene which is already pathmapped
                continue
            # Cinema 4D 2027.1 also reports Redshift's texture-cache copy of each
            # asset-database texture, on the same node. Writing that copy replaces
            # the texture with a cache path, which Redshift renders black.
            asset_path = str(filename).partition("?")[0].lower()
            if asset_path.startswith("asset://") and asset_path.endswith(".rstexbin"):
                continue
            mapped_path = self.map_path(filename)
            if mapped_path == filename and self._is_motion_tracker_footage(owner, param_id):
                # GetAllAssetsNew reports every frame of a tracker footage sequence.
                # Assigning those filenames is expensive and changes the selected
                # sequence file. Leave the tracker intact when its
                # footage does not need path mapping.
                continue
            # note: we can't skip if mapped_path == filename because some internal
            # references in other owner types may need to be updated

            is_legacy_redshift_gv_node = self._is_legacy_redshift_gv_node(owner, param_id)
            # whether we have done owner[param_id] = mapped_path
            attempted_basic_path_mapping_approach = False
            try:
                success = self._pathmap_recognized_types(
                    owner, param_id, filename, node_space, node_path, mapped_path
                )

                if not success:
                    if is_legacy_redshift_gv_node:
                        print(
                            f"WARNING: legacy Redshift GraphView texture '{filename}' could not be "
                            "path mapped because no matching texture parameter was found."
                        )
                        continue
                    print(
                        f"WARNING: asset wasn't recognized. Attempting to path map {owner}[{param_id}] = {mapped_path}"
                    )
                    attempted_basic_path_mapping_approach = True
                    owner[param_id] = mapped_path

            except Exception as e:  # noqa: BLE001 - continue remapping independent scene assets
                print(
                    f"WARNING: asset with asset owner '{owner}', asset paramId {param_id}, filename "
                    f"'{filename}', nodeSpace '{node_space}', and nodePath '{node_path}' could not be path "
                    f"mapped. Error: {e} {traceback.format_exc()}"
                )
                if not attempted_basic_path_mapping_approach and not is_legacy_redshift_gv_node:
                    print(
                        f"Attempting to use basic path mapping {owner}[{param_id}] = {mapped_path}"
                    )
                    try:
                        owner[param_id] = mapped_path
                    except Exception as f:  # noqa: BLE001 - C4D owners expose varying setters
                        print(
                            f"{owner}[{param_id}] = {mapped_path} failed. Error: {f} {traceback.format_exc()}"
                        )

        if self.has_unmapped_pyro:
            print(
                "Pyro elements were detected in the scene. If the pyro is not appearing in the "
                "output, the you can use one of the following approaches to resolve the issue:\n"
                " * Update the scene assets to use localized paths (Project Asset Inspector => [select all assets] => Asset => Localize Filenames)\n"
                " * Save the scene using 'Save Project with Assets'\n"
                " * Submit the scene with the 'Save Cinema 4D project with assets before submission' option"
            )

    def _pathmap_recognized_types(
        self, owner, param_id, filename, node_space, node_path, mapped_path
    ) -> bool:
        """
        Applies path mapping to recognized owner types.

        Returns True if the owner is recognized and has been path mapped.
        Returns False otherwise.
        """
        if isinstance(owner, c4d.BaseShader):
            # C4D classic textures
            return self._pathmap_base_shader(owner, param_id, mapped_path)

        if isinstance(owner, c4d.BaseObject):
            # Redshift light textures
            return self._pathmap_base_object(owner, mapped_path)

        if isinstance(owner, c4d.documents.BaseVideoPost):
            # PostFX, e.g. LUT files or background files
            return self._pathmap_base_video_post(owner, mapped_path)

        if isinstance(owner, c4d.BaseMaterial):
            # Redshift node-based materials
            return self._pathmap_base_material(owner, node_space, node_path, mapped_path)

        if self._is_legacy_redshift_gv_node(owner, param_id):
            # Legacy Redshift GraphView materials store an image path in a
            # texture-data DescID, but GetAllAssetsNew reports paramId=-1.
            return self._pathmap_gv_node(owner, filename, mapped_path)

        return False

    @staticmethod
    def _is_motion_tracker_footage(owner, param_id) -> bool:
        """Return whether an asset is a Motion Tracker's footage reference."""
        if param_id != MOTION_TRACKER_FOOTAGE_PARAMETER:
            return False
        try:
            return isinstance(owner, c4d.modules.motiontracker.MotionTrackerObject)
        except (AttributeError, TypeError):
            # Preserve existing asset handling when the SDK type cannot be inspected.
            return False

    @staticmethod
    def _is_legacy_redshift_gv_node(owner, param_id) -> bool:
        """Return whether an asset owner is a legacy Redshift GraphView node."""
        if param_id != -1:
            return False
        try:
            return isinstance(owner, c4d.modules.graphview.GvNode)
        except (AttributeError, TypeError):
            # GraphView is not available in every C4D configuration. Keep
            # remapping other scene assets when its type cannot be inspected.
            return False

    def _pathmap_gv_node(self, owner, filename, mapped_path) -> bool:
        """Path map a legacy Redshift GraphView texture node."""
        operator_container = owner.GetOperatorContainer()
        normalized_filename = str(filename).replace("\\", "/")
        filename_basename = os.path.basename(normalized_filename)
        exact_matches = []
        basename_matches = []
        for index in range(len(operator_container)):
            parameter_id = operator_container.GetIndexId(index)
            if operator_container.GetType(parameter_id) != REDSHIFT_TEXTURE_DATA_TYPE:
                continue

            desc_id = c4d.DescID(
                c4d.DescLevel(parameter_id, REDSHIFT_TEXTURE_DATA_TYPE),
                c4d.DescLevel(c4d.REDSHIFT_FILE_PATH, c4d.DTYPE_STRING, 0),
            )
            existing_path = owner[desc_id]
            if not existing_path:
                continue
            normalized_existing_path = str(existing_path).replace("\\", "/")
            if normalized_existing_path == normalized_filename:
                exact_matches.append(desc_id)
                continue

            existing_basename = os.path.basename(normalized_existing_path)
            if existing_basename == filename_basename:
                basename_matches.append(desc_id)

        if exact_matches:
            for desc_id in exact_matches:
                owner[desc_id] = mapped_path
            return True

        if len(basename_matches) == 1:
            owner[basename_matches[0]] = mapped_path
            return True

        if len(basename_matches) > 1:
            print(
                f"WARNING: Unable to path map legacy Redshift GraphView texture '{filename}' "
                "because multiple texture parameters have the same filename."
            )
            # Avoid the unsafe owner[-1] fallback.
            return False

        return False

    def _pathmap_base_shader(self, owner, param_id, mapped_path) -> bool:
        # C4D classic materials have a param ID other than -1
        if param_id != -1:
            owner[param_id] = mapped_path
            return True
        return False

    def _pathmap_base_object(self, owner, mapped_path) -> bool:
        # c4d.BaseObject e.g. Redshift light texture
        mapped = False
        for item in [
            c4d.REDSHIFT_LIGHT_PHYSICAL_TEXTURE,
            c4d.REDSHIFT_LIGHT_DOME_TEX0,
            c4d.REDSHIFT_LIGHT_DOME_TEX1,
        ]:
            # there are three types of textures for Redshift lights.
            # For each type of texture, we check if the texture is specified,
            # and if it is, we override the path
            desc_id = c4d.DescID(
                c4d.DescLevel(item, REDSHIFT_TEXTURE_DATA_TYPE),
                c4d.DescLevel(c4d.REDSHIFT_FILE_PATH, c4d.DTYPE_STRING, 0),
            )
            existing_path = owner[desc_id]
            if existing_path:
                owner[desc_id] = mapped_path
                mapped = True

        if hasattr(c4d, "Opyro") and owner.GetType() == c4d.Opyro:
            # Opyro (i.e. Pyro output starting in C4D 2026) actually breaks if you try
            # to pathmap it, so we will simply return True to indicate that all applicable
            # pathmapping operations (i.e. none) are complete.
            self.has_unmapped_pyro = True
            return True

        return mapped

    def _pathmap_base_video_post(self, owner, mapped_path) -> bool:
        # PostFX, e.g. LUT files or background files
        path = owner[c4d.REDSHIFT_POSTEFFECTS_LUT_FILE]
        if path:
            owner[c4d.REDSHIFT_POSTEFFECTS_LUT_FILE] = mapped_path
            return True
        return False

    def _pathmap_base_material(self, owner, node_space, node_path, mapped_path) -> bool:
        # Redshift materials
        if not (node_path and node_space == "com.redshift3d.redshift4c4d.class.nodespace"):
            return False

        # Redshift node
        node_material = owner.GetNodeMaterialReference()
        graph = node_material.GetGraph(maxon.Id(node_space))
        with graph.BeginTransaction() as transaction:
            node = graph.GetNode(maxon.NodePath(node_path))
            node_id = node.GetId().ToString()
            if node_id.split("@")[0] == "texturesampler":
                path_port = (
                    node.GetInputs()
                    .FindChild("com.redshift3d.redshift4c4d.nodes.core.texturesampler.tex0")
                    .FindChild("path")
                )
                path_port.SetDefaultValue(mapped_path)
            else:
                print(f"Unrecognized nodeId {node_id}")
                return False
            transaction.Commit()
        return True

    @staticmethod
    def _parse_frame_range(frame_value) -> tuple[int, int]:
        """Parse a frame value into (start, end). Handles '5', '5-5', and '1-10'."""
        frame_str = str(frame_value).strip()
        if "-" in frame_str:
            parts = frame_str.split("-", 1)
            return int(parts[0]), int(parts[1])
        frame = int(frame_str)
        return frame, frame

    def _raise_on_render_error(self, result: int) -> None:
        """Raise if a RenderDocument result is an error (or unrecognized)."""
        result_description = _RENDERRESULT.get(result)
        if result_description is None:
            raise RuntimeError(f"Error: unhandled render result: {result}")
        if result != c4d.RENDERRESULT_OK:
            raise RuntimeError(f"Error: render result: {result_description}")

    def start_render(self, data: dict) -> None:
        if self.cached_text_was_used_in_previous_frame:
            # Close and then reload document since we collapsed some text in the previous frame
            # and it can no longer be animated.
            # Reloading the document will allow the next frame to have correct data.
            self._reload_document()

        self.render_data = self.doc.GetActiveRenderData()
        self.render_data[c4d.RDATA_FRAMESEQUENCE] = c4d.RDATA_FRAMESEQUENCE_MANUAL

        frame_value = self.render_kwargs.get(FRAME_KEY, data[FRAME_KEY])
        start_frame, end_frame = self._parse_frame_range(frame_value)
        self.render_kwargs[FRAME_KEY] = start_frame

        fps = self.render_data[c4d.RDATA_FRAMERATE]
        self.render_data[c4d.RDATA_FRAMEFROM] = c4d.BaseTime(start_frame, fps)
        self.render_data[c4d.RDATA_FRAMETO] = c4d.BaseTime(end_frame, fps)
        self.render_data[c4d.RDATA_FRAMESTEP] = 1

        if self.render_data[c4d.RDATA_PATH]:
            self.render_data[c4d.RDATA_PATH] = self.map_path(self.render_data[c4d.RDATA_PATH])
        if (
            self.render_data[c4d.RDATA_MULTIPASS_SAVEIMAGE]
            and self.render_data[c4d.RDATA_MULTIPASS_FILENAME]
        ):
            self.render_data[c4d.RDATA_MULTIPASS_FILENAME] = self.map_path(
                self.render_data[c4d.RDATA_MULTIPASS_FILENAME]
            )

        # Set up tile rendering if this is a tile render action
        tile_action = data.get("tile_action", "")
        is_tile_render = tile_action == "render"
        tile_ctx = None  # created in the render branch below, just before rendering

        width = int(self.render_data[c4d.RDATA_XRES])
        height = int(self.render_data[c4d.RDATA_YRES])
        rd = self.render_data.GetDataInstance()

        self.cached_text_was_used_in_previous_frame = self._cache_text_if_needed(
            c4d.BaseTime(start_frame, fps)
        )

        render_flags = c4d.RENDERFLAGS_EXTERNAL | c4d.RENDERFLAGS_SHOWERRORS

        # Non-tile OCIO workaround: RenderDocument's internal save does not bake the
        # OCIO View Transform (a Cinema 4D SDK bug), so ordinary renders are written
        # un-tone-mapped (dark/"Raw"). We disable the render-time bake and render ONE
        # frame per RenderDocument call, so each frame's render-space bitmap can be
        # OCIO-baked into its beauty file afterwards. (A single RenderDocument over a
        # frame range leaves only the last frame in the bitmap, so the earlier frames
        # could not be baked.) See tile_rendering.bake_full_frame_beauty.
        # Only 8-bit display output needs the view transform baked (float/EXR stays
        # scene-linear), so restrict the per-frame path to that case -- other outputs
        # keep the original single range render.
        bake_ocio = (
            not is_tile_render
            and hasattr(c4d, "RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER")
            and self.render_data[c4d.RDATA_SAVEIMAGE]
            and self.render_data[c4d.RDATA_FORMAT] in tile_rendering.FORMAT_MAP
            and self.render_data[c4d.RDATA_FORMATDEPTH] == c4d.RDATA_FORMATDEPTH_8
        )
        if bake_ocio:
            # Disable the render-time bake, restoring it afterwards (the document is
            # reused across renders in a session) -- mirrors the tile path, which saves
            # and restores this flag in finalize_tile_render.
            orig_bake_flag = rd.GetBool(c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER)
            rd[c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER] = False
            try:
                for frame in range(start_frame, end_frame + 1):
                    self.render_data[c4d.RDATA_FRAMEFROM] = c4d.BaseTime(frame, fps)
                    self.render_data[c4d.RDATA_FRAMETO] = c4d.BaseTime(frame, fps)
                    frame_rd = self.render_data.GetDataInstance()
                    # Render into a float bitmap so the OCIO view transform is baked from
                    # full-precision render-space data (baking 8-bit data would band the
                    # gradients) -- same rationale as the tile path's create_tile_bitmap.
                    frame_bm = bitmaps.MultipassBitmap(width, height, c4d.COLORMODE_RGBf)
                    result = c4d.documents.RenderDocument(
                        self.doc, frame_rd, frame_bm, render_flags, prog=progress_callback
                    )
                    self._raise_on_render_error(result)
                    ocio_bake.bake_full_frame_beauty(
                        frame_bm, frame_rd, self.render_data, self.doc, frame
                    )
            finally:
                rd[c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER] = orig_bake_flag
        else:
            if is_tile_render:
                # setup_tile_render restores its own mutations if it raises;
                # the try/finally below covers everything after it returns.
                tile_ctx = tile_rendering.setup_tile_render(self.render_data, data)
            # 32-bit float OCIO workaround (issue #540): RenderDocument's save
            # applies a colorspace conversion to float output (EXR, HDR, 32-bit
            # TIFF) that local renders do not, shifting colors. This conversion
            # is distinct from the view-transform tone-mapping the 8-bit path
            # re-applies. Disable the render-time bake so the save writes the
            # same data as a local render (verified byte-identical for EXR, HDR,
            # and 32-bit TIFF; a measured no-op for 8/16-bit PNG, including
            # 8-bit multi-pass files alongside a float beauty). Tile renders
            # manage this flag in tile_rendering.setup/finalize_tile_render, so
            # the handler must not touch it here; float tiles route through
            # C4D's internal save with the bake disabled (same mechanism).
            disable_ocio_bake = (
                not is_tile_render
                and hasattr(c4d, "RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER")
                and self.render_data[c4d.RDATA_FORMATDEPTH] == c4d.RDATA_FORMATDEPTH_32
            )
            # Sentinel so the finally can tell "never disabled" from "disabled to
            # a real value"; keeps the mutation and its restore in one try block.
            orig_bake_flag = None
            try:
                if disable_ocio_bake:
                    orig_bake_flag = rd.GetBool(c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER)
                    rd[c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER] = False
                    print(
                        "Disabling render-time OCIO bake for 32-bit float output "
                        "(see issue #540)"
                    )
                if is_tile_render:
                    if (
                        tile_ctx is not None
                        and tile_ctx.internal_save_base
                        and not self.render_data[c4d.RDATA_MULTIPASS_SAVEIMAGE]
                    ):
                        # Float tile, beauty only: C4D writes the tile from its
                        # own internal save, so this bitmap is a write-only sink
                        # whose pixels are never read (finalize crops from the
                        # saved file). A cheap RGB bitmap is ~5x smaller than the
                        # RGBf+alpha one and produces byte-identical output
                        # (verified on 2026 + Redshift). NOT used when multi-pass
                        # saving is on: C4D writes the multi-pass layers FROM this
                        # bitmap, and a plain RGB bitmap drops the alpha pass.
                        bm = bitmaps.MultipassBitmap(width, height, c4d.COLORMODE_RGB)
                    else:
                        bm = tile_rendering.create_tile_bitmap(width, height)
                else:
                    bm = bitmaps.MultipassBitmap(width, height, c4d.COLORMODE_RGB)
                result = c4d.documents.RenderDocument(
                    self.doc, rd, bm, render_flags, prog=progress_callback
                )
                self._raise_on_render_error(result)
                if is_tile_render and tile_ctx is not None:
                    # Post-render tile processing: OCIO bake, crop, save tile
                    tile_rendering.finalize_tile_render(
                        bm, rd, tile_ctx, self.render_data, start_frame
                    )
            finally:
                if orig_bake_flag is not None:
                    rd[c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER] = orig_bake_flag
                if tile_ctx is not None:
                    # Safe to call again after a successful finalize (no-op);
                    # covers every exception path (allocation, render, finalize)
                    # so mutated state cannot leak into the next task.
                    tile_rendering.restore_tile_render_state(self.render_data, rd, tile_ctx)

        print("Finished Rendering")

    def assemble_tiles(self, data: dict) -> None:
        """Assemble tile images into a single full-resolution image."""
        tile_rendering.assemble_tiles(self.doc, data, self.map_path)

    def output_path(self, data: dict) -> None:
        output_path = data.get(OUTPUT_PATH_KEY, "")
        self.render_kwargs[OUTPUT_PATH_KEY] = output_path
        if output_path:
            doc = c4d.documents.GetActiveDocument()
            render_data = doc.GetActiveRenderData()
            render_data[c4d.RDATA_PATH] = self.map_path(output_path)

    def multi_pass_path(self, data: dict) -> None:
        multi_pass_path = data.get(MULTIPASS_PATH_KEY, "")
        self.render_kwargs[MULTIPASS_PATH_KEY] = multi_pass_path
        if multi_pass_path:
            doc = c4d.documents.GetActiveDocument()
            render_data = doc.GetActiveRenderData()
            render_data[c4d.RDATA_MULTIPASS_FILENAME] = self.map_path(multi_pass_path)

    def set_take(self, data: dict) -> None:
        """
        Sets the take to render

        Args:
            data (dict):
        """
        take_name = data.get(TAKE_KEY, "")
        self.render_kwargs[TAKE_KEY] = take_name
        doc = c4d.documents.GetActiveDocument()
        take_data = doc.GetTakeData()
        if not take_data:
            return

        def get_child_takes(take):
            child_takes = take.GetChildren()
            all_takes = child_takes
            if child_takes:
                for child_take in child_takes:
                    all_takes.extend(get_child_takes(child_take))
            return all_takes

        main_take = take_data.GetMainTake()
        all_takes = [main_take] + get_child_takes(main_take)

        matched_take = None
        for take in all_takes:
            if take.GetName() == take_name:
                matched_take = take
                break

        if matched_take is None:
            raise RuntimeError(f"Take not found: {take_name}")

        take_data.SetCurrentTake(matched_take)

    def use_cached_text(self, data: dict) -> None:
        """
        Sets whether text should be cached on Linux

        Args:
            data (dict): the data of whether to cache the text in the format {USE_CACHED_TEXT_KEY: bool}
        """
        self.render_kwargs[USE_CACHED_TEXT_KEY] = bool(int(data.get(USE_CACHED_TEXT_KEY, 0)))

    def set_frame(self, data: dict) -> None:
        """
        Sets the frame or frame range to render.

        Accepts a single frame (e.g. "5") or a contiguous range (e.g. "1-10")
        from the TASK_CHUNKING extension.

        Args:
            data (dict):
        """
        self.render_kwargs[FRAME_KEY] = data[FRAME_KEY]

    def set_scene_file(self, data: dict) -> None:
        """
        Opens the scene file in Cinema4D.

        Args:
            data (dict): The data given from the Adaptor. Keys expected: ['scene_file']

        Raises:
            FileNotFoundError: If path to the scene file does not yield a file
        """
        scene_file = data.get(SCENE_FILE_KEY, "")
        self.render_kwargs[SCENE_FILE_KEY] = data[SCENE_FILE_KEY]
        if not os.path.isfile(scene_file):
            raise FileNotFoundError(f"The scene file '{scene_file}' does not exist")
        doc = c4d.documents.LoadDocument(
            scene_file, c4d.SCENEFILTER_OBJECTS | c4d.SCENEFILTER_MATERIALS
        )
        if doc is None:
            raise RuntimeError(
                f"Failed to load the scene file '{scene_file}'. The file may be corrupt or not a valid Cinema 4D document."
            )
        # Build animations, caches and expressions for all frames in the document.
        # This is essential for dynamic content like Pyro simulations (fluid/smoke effects)
        # which would otherwise render as blank. The parameters ensure all necessary
        # elements (animation, expressions, caches) are processed.
        doc.ExecutePasses(
            bt=None, animation=True, expressions=True, caches=True, flags=c4d.BUILDFLAGS_NONE
        )

        c4d.documents.InsertBaseDocument(doc)
        c4d.documents.SetActiveDocument(doc)
        self.doc = doc
        self._remap_assets()

    def _has_cached_text(self, objects: list[Any]) -> bool:
        for obj in objects:
            font_container = obj[self.C4D_FONT_INDEX]
            font = font_container.GetFont()
            if font:
                return True
            children = obj.GetChildren()
            if children and self._has_cached_text(children):
                return True
        return False

    def _get_all_text_objects(self, objects: list[Any]) -> list[Any]:
        """
        Retrieves all text objects in the scene. They will be listed with
        all children objects AFTER (higher index in the list than) their parent objects.
        """
        text_objects = []
        for obj in objects:
            font_container = obj[self.C4D_FONT_INDEX]
            font = font_container.GetFont()
            if font:
                text_objects.append(obj)
            # all objects, including text itself, can have nested text objects that also need to be cached
            children = obj.GetChildren()
            if children:
                text_objects += self._get_all_text_objects(children)

        return text_objects

    def _cache_text_if_needed(self, frame_time: c4d.BaseTime) -> bool:
        """
        On cross-platform submissions, Cinema 4D sometimes handles fonts incorrectly.

        To work around this, the user can select the `Use cached text during render` option in the submitter
        This will convert the text to polygons for each frame, rather than procedurally generating text.

        This option is most often used on Linux, which doesn't support procedural font rendering.
        However, it is also relevant to cross-platform submissions from Mac -> Windows.

        If text caching is needed, this function will cache the text. Otherwise, it is a no-op.

        Returns True if text has been cached. Returns False otherwise.
        """
        if (
            USE_CACHED_TEXT_KEY not in self.render_kwargs
            or not self.render_kwargs[USE_CACHED_TEXT_KEY]
        ):
            print(
                "If you see incorrect fonts or missing text, try the 'Use cached text during render' option "
                "under 'Job-specific settings' in the submitter."
            )
            return False

        found_font = self._has_cached_text(self.doc.GetObjects())

        if not found_font:
            print("No fonts were found in the scene, no need to cache text.")
            return False

        print("Fonts were found in the scene")

        print("Setting the correct frame/time to determine text location.")
        c4d.documents.SetDocumentTime(self.doc, frame_time)

        print(f"Animating the text for frame {self.render_kwargs[FRAME_KEY]}.")
        self.doc.ExecutePasses(
            bt=None, animation=True, expressions=True, caches=True, flags=c4d.BUILDFLAGS_NONE
        )
        print("The location of the text was recalculated. Refreshing the text object list.")

        # we do this a second time in case objects are recalculated and have different references
        text_objects = self._get_all_text_objects(self.doc.GetObjects())

        if not text_objects:
            print("No text objects were found in the scene after animation.")
            return False

        print(f"Text objects found in scene after animation: {text_objects}")

        # The _get_all_text_objects() function returns all text objects with the parent objects first, then children
        # objects. However, in the modeling command below, we actually need to list the children objects before the
        # parent objects so that each object reference remains valid when modified in order.
        #
        # For example, if there is parent text and child text, and the parent text is made editable (converted to
        # polygons) first, then the child reference will no longer be valid. This breaks the child reference and causes
        # a segmentation fault.
        # However, if we convert the child text to polygons first, the parent text will still be valid and can be converted
        # to polygons as well.
        text_objects.reverse()

        print("Converting all parameterized text objects to polygons for correct rendering.")
        c4d.utils.SendModelingCommand(
            command=c4d.MCOMMAND_MAKEEDITABLE,  # convert the cached parameterized text to polygons
            list=text_objects,
            mode=c4d.MODELINGCOMMANDMODE_ALL,  # apply to all points/polygons
            doc=self.doc,
            flags=c4d.MODELINGCOMMANDFLAGS_CREATEUNDO,  # apply to the current document
        )
        print("Successfully converted all text objects to polygons.")

        return True

    def _reload_document(self) -> None:
        c4d.documents.KillDocument(c4d.documents.GetActiveDocument())
        for action in [SCENE_FILE_KEY, TAKE_KEY, OUTPUT_PATH_KEY, MULTIPASS_PATH_KEY]:
            if action in self.render_kwargs:
                self.action_dict[action]({action: self.render_kwargs[action]})
