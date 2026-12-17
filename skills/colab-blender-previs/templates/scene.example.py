"""Example Blender Python (bpy) previs scene template.

Copy this file to `<project-dir>/scene.py` and iterate on environment blocking,
external `.glb`/`.fbx` asset imports, directional lighting, and camera motion.

Render settings (Cycles CUDA, resolution, FPS, PNG sequence, Depth Pass) are
configured automatically by `render_wrapper.py` after `build_scene()` returns.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import bpy


ASSETS_DIR = Path(os.environ.get("PREVIS_ASSETS_DIR", "/content/previs/assets"))
FRAME_START = int(os.environ.get("PREVIS_FRAME_START", "1"))
FRAME_END = int(os.environ.get("PREVIS_FRAME_END", "120"))


def clear_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)


def make_grey_material(name: str, color: tuple[float, float, float, float], roughness: float = 0.7):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = color
        bsdf.inputs["Roughness"].default_value = roughness
    return mat


def import_optional_asset(filename: str) -> None:
    """Import a .glb/.gltf or .fbx asset from `assets/` if present."""
    asset_path = ASSETS_DIR / filename
    if not asset_path.exists():
        return
    ext = asset_path.suffix.lower()
    if ext in {".glb", ".gltf"}:
        bpy.ops.import_scene.gltf(filepath=str(asset_path))
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=str(asset_path))


def build_scene() -> None:
    clear_scene()
    scene = bpy.context.scene

    mat_floor = make_grey_material("FloorGrey", (0.18, 0.19, 0.21, 1.0), roughness=0.45)
    mat_wall = make_grey_material("WallGrey", (0.32, 0.34, 0.38, 1.0), roughness=0.8)
    mat_subject = make_grey_material("SubjectProxy", (0.72, 0.52, 0.36, 1.0), roughness=0.5)

    # 1. Ground plane & corridor blocking
    bpy.ops.mesh.primitive_plane_add(size=40.0, location=(0.0, 0.0, 0.0))
    bpy.context.active_object.data.materials.append(mat_floor)

    for side in (-4.5, 4.5):
        for idx in range(5):
            bpy.ops.mesh.primitive_cube_add(
                size=1.0,
                location=(side, idx * 4.0 - 4.0, 3.0),
                scale=(1.2, 3.2, 6.0),
            )
            bpy.context.active_object.data.materials.append(mat_wall)

    # 2. Subject proxy (replace with `import_optional_asset("hero.glb")` for real characters)
    bpy.ops.mesh.primitive_cylinder_add(radius=0.35, depth=1.7, location=(0.0, 2.0, 0.85))
    subject = bpy.context.active_object
    subject.name = "HeroProxy"
    subject.data.materials.append(mat_subject)

    # Simple forward walk blocking
    subject.location = (0.0, 0.0, 0.85)
    subject.keyframe_insert(data_path="location", frame=FRAME_START)
    subject.location = (0.0, 6.0, 0.85)
    subject.keyframe_insert(data_path="location", frame=FRAME_END)

    # 3. Directional key light + subtle ambient world
    world = bpy.data.worlds.new("PrevisWorld")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg:
        bg.inputs["Color"].default_value = (0.08, 0.10, 0.14, 1.0)
        bg.inputs["Strength"].default_value = 0.6

    bpy.ops.object.light_add(type="SUN", location=(6.0, -4.0, 10.0))
    sun = bpy.context.active_object
    sun.data.energy = 3.5
    sun.rotation_euler = (math.radians(52), math.radians(15), math.radians(35))

    # 4. Camera with Track-To subject and smooth dolly-in move
    bpy.ops.object.camera_add(location=(2.2, -5.0, 1.65))
    cam = bpy.context.active_object
    cam.data.lens = 35.0
    scene.camera = cam

    track = cam.constraints.new(type="TRACK_TO")
    track.target = subject
    track.track_axis = "TRACK_NEGATIVE_Z"
    track.up_axis = "UP_Y"

    cam.location = (2.4, -5.5, 1.7)
    cam.keyframe_insert(data_path="location", frame=FRAME_START)
    cam.location = (1.1, 1.5, 1.45)
    cam.keyframe_insert(data_path="location", frame=FRAME_END)
