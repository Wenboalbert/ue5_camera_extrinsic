import unreal
import json
import os
import math
import re


OUTPUT_DIR = r"C:\Temp\camera_exports"
SCALE_CM_TO_M = 0.01


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "_", name)


def set_sequencer_frame(subsystem, frame_num: int):
    # Handle API signature differences across UE5 versions.
    try:
        subsystem.set_current_time(unreal.FrameNumber(frame_num))
        return
    except Exception:
        pass
    try:
        subsystem.set_current_time(frame_num)
        return
    except Exception:
        pass
    try:
        unreal.LevelSequenceEditorBlueprintLibrary.set_current_time(frame_num)
        return
    except Exception as e:
        raise RuntimeError(f"Failed to set Sequencer frame {frame_num}: {e}")


def get_opencv_c2w(camera_actor):
    """
    Convert UE camera world transform to OpenCV-style Camera-to-World (C2W) 4x4.

    UE world axes:
        X = Forward
        Y = Right
        Z = Up

    OpenCV camera axes:
        X = Right
        Y = Down
        Z = Forward

    Translation unit: centimeters -> meters.
    """
    transform = camera_actor.get_actor_transform()
    forward = transform.get_unit_axis(unreal.Axis.X)
    right = transform.get_unit_axis(unreal.Axis.Y)
    up = transform.get_unit_axis(unreal.Axis.Z)

    loc = transform.translation
    tx = loc.x * SCALE_CM_TO_M
    ty = loc.y * SCALE_CM_TO_M
    tz = loc.z * SCALE_CM_TO_M

    c2w = [
        [right.x, -up.x, forward.x, tx],
        [right.y, -up.y, forward.y, ty],
        [right.z, -up.z, forward.z, tz],
        [0.0, 0.0, 0.0, 1.0],
    ]
    return c2w


def c2w_to_w2c(c2w):
    """
    Invert rigid transform:
    W2C = [R^T, -R^T t]
    """
    r00, r01, r02, tx = c2w[0]
    r10, r11, r12, ty = c2w[1]
    r20, r21, r22, tz = c2w[2]

    rt00, rt01, rt02 = r00, r10, r20
    rt10, rt11, rt12 = r01, r11, r21
    rt20, rt21, rt22 = r02, r12, r22

    itx = -(rt00 * tx + rt01 * ty + rt02 * tz)
    ity = -(rt10 * tx + rt11 * ty + rt12 * tz)
    itz = -(rt20 * tx + rt21 * ty + rt22 * tz)

    return [
        [rt00, rt01, rt02, itx],
        [rt10, rt11, rt12, ity],
        [rt20, rt21, rt22, itz],
        [0.0, 0.0, 0.0, 1.0],
    ]


def get_intrinsics(camera_actor):
    cam_comp = camera_actor.get_cine_camera_component()
    filmback = cam_comp.filmback
    return {
        "focal_length_mm": float(cam_comp.current_focal_length),
        "sensor_width_mm": float(filmback.sensor_width),
        "sensor_height_mm": float(filmback.sensor_height),
        "camera_angle_x": float(math.radians(cam_comp.field_of_view)),
    }


def _binding_objects(subsystem, binding_proxy):
    # Try subsystem API first, then blueprint library fallback.
    try:
        return subsystem.get_bound_objects(binding_proxy)
    except Exception:
        pass
    try:
        return unreal.LevelSequenceEditorBlueprintLibrary.get_bound_objects(binding_proxy)
    except Exception:
        pass
    return []


def resolve_sequence_bound_cine_cameras(sequence, subsystem):
    cameras = {}
    bindings = []

    if hasattr(sequence, "get_bindings"):
        try:
            bindings = sequence.get_bindings()
        except Exception:
            bindings = []

    for binding in bindings:
        objs = _binding_objects(subsystem, binding)
        for obj in objs:
            actor = None

            if isinstance(obj, unreal.CineCameraActor):
                actor = obj
            elif hasattr(obj, "get_owner"):
                try:
                    owner = obj.get_owner()
                    if isinstance(owner, unreal.CineCameraActor):
                        actor = owner
                except Exception:
                    pass

            if actor:
                cameras[actor.get_path_name()] = actor

    return list(cameras.values())


def export_bound_sequencer_cameras():
    subsystem = unreal.get_editor_subsystem(unreal.LevelSequenceEditorSubsystem)
    sequence = subsystem.get_current_level_sequence()

    if not sequence:
        unreal.log_error("Please open a Level Sequence in the editor first.")
        return

    start_frame = int(sequence.get_playback_start())
    end_frame = int(sequence.get_playback_end())

    # Move to start first to help binding resolution.
    set_sequencer_frame(subsystem, start_frame)
    unreal.EditorLevelLibrary.editor_invalidate_viewports()

    cameras = resolve_sequence_bound_cine_cameras(sequence, subsystem)
    if not cameras:
        unreal.log_error("No CineCameraActor bound to the current Level Sequence.")
        return

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    per_camera_data = {}
    for cam in cameras:
        cam_name = cam.get_actor_label()
        per_camera_data[cam_name] = {
            "camera_name": cam_name,
            "camera_model": "OPENCV",
            "frames": [],
        }

    unreal.log(
        f"Exporting only sequence-bound cameras: {len(cameras)} cameras, frame range [{start_frame}, {end_frame}]"
    )

    for frame_num in range(start_frame, end_frame + 1):
        set_sequencer_frame(subsystem, frame_num)
        unreal.EditorLevelLibrary.editor_invalidate_viewports()

        for cam in cameras:
            cam_name = cam.get_actor_label()
            intr = get_intrinsics(cam)
            c2w = get_opencv_c2w(cam)
            w2c = c2w_to_w2c(c2w)

            per_camera_data[cam_name]["frames"].append(
                {
                    "frame_id": frame_num,
                    "file_path": f"./images/{sanitize_filename(cam_name)}/{frame_num:04d}.png",
                    "transform_matrix": c2w,  # Extrinsic C2W
                    "world_to_camera": w2c,  # Extrinsic W2C
                    "focal_length_mm": intr["focal_length_mm"],
                    "sensor_width_mm": intr["sensor_width_mm"],
                    "sensor_height_mm": intr["sensor_height_mm"],
                    "camera_angle_x": intr["camera_angle_x"],
                }
            )

    for cam_name, data in per_camera_data.items():
        out_path = os.path.join(OUTPUT_DIR, f"{sanitize_filename(cam_name)}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
        unreal.log_warning(f"Exported: {out_path}")

    unreal.log_warning(f"Done. Output directory: {OUTPUT_DIR}")


export_bound_sequencer_cameras()
