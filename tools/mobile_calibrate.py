"""Generate printable ArUco tags and calibrate a camera for mobile ReFind."""

import argparse
import json
import sys
from math import ceil, isfinite
from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def _print_tags(args):
    dictionary_id = getattr(cv2.aruco, args.dictionary, None)
    if not args.dictionary.startswith("DICT_") or not isinstance(dictionary_id, int):
        raise ValueError(f"Unknown ArUco dictionary: {args.dictionary}")
    dictionary = cv2.aruco.getPredefinedDictionary(dictionary_id)
    if any(not 0 <= marker_id < len(dictionary.bytesList) for marker_id in args.ids):
        raise ValueError("One or more requested IDs are outside the dictionary")
    if not isfinite(args.size_mm) or args.size_mm <= 0:
        raise ValueError("--size-mm must be positive and finite")

    dpi = 300
    pixels = round(args.size_mm * dpi / 25.4)
    cells = dictionary.markerSize + 2
    if pixels < cells:
        raise ValueError("Requested marker is too small to print")
    margin = ceil(pixels / cells)
    args.output.mkdir(parents=True, exist_ok=True)
    for marker_id in dict.fromkeys(args.ids):
        tag = cv2.aruco.generateImageMarker(dictionary, marker_id, pixels)
        tag = np.pad(tag, margin, constant_values=255)
        filename = args.output / f"aruco-{marker_id}.png"
        Image.fromarray(tag).save(filename, dpi=(dpi, dpi))
        print(filename)


def _calibrate_camera(args):
    if min(args.columns, args.rows) < 3:
        raise ValueError("Enter the number of inner corners, at least three per dimension")
    if not isfinite(args.square_mm) or args.square_mm <= 0:
        raise ValueError("--square-mm must be positive and finite")
    if not args.images_dir.is_dir():
        raise ValueError(f"Image directory not found: {args.images_dir}")

    shape = (args.columns, args.rows)
    chessboard = np.zeros((args.columns * args.rows, 3), dtype=np.float32)
    chessboard[:, :2] = np.mgrid[0:args.columns, 0:args.rows].T.reshape(-1, 2)
    chessboard *= args.square_mm / 1000
    image_points = []
    image_size = None
    for path in sorted(args.images_dir.iterdir()):
        if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".bmp"} or not path.is_file():
            continue
        # imdecode supports filenames containing non-ASCII text on Windows.
        image = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            print(f"Skipped unreadable image {path.name}", file=sys.stderr)
            continue
        found, corners = cv2.findChessboardCornersSB(image, shape)
        if not found:
            print(f"Skipped image without a complete board {path.name}", file=sys.stderr)
            continue
        if image_size is not None and image_size != image.shape[::-1]:
            raise ValueError("All accepted images must have the same resolution")
        image_size = image.shape[::-1]
        image_points.append(corners)

    if len(image_points) < 3:
        raise ValueError("At least three photos with a complete checkerboard at different poses are required")
    error, matrix, distortion, _, _ = cv2.calibrateCamera(
        [chessboard] * len(image_points), image_points, image_size, None, None,
    )
    if not isfinite(error) or not np.all(np.isfinite(matrix)) or not np.all(np.isfinite(distortion)):
        raise ValueError("Calibration failed to converge; capture more varied checkerboard poses")
    print(f"Used {len(image_points)} images, reprojection RMS {error:.3f} px", file=sys.stderr)
    print(json.dumps({
        "image_size": image_size,
        "camera_matrix": matrix.tolist(),
        "dist_coeffs": distortion.flatten().tolist(),
    }, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    tags = commands.add_parser("tags", help="Generate bordered, 300 dpi PNGs for surveyed tags")
    tags.add_argument("--output", type=Path, required=True)
    tags.add_argument("--size-mm", type=float, required=True, help="Size of the black marker square")
    tags.add_argument("--dictionary", default="DICT_4X4_50")
    tags.add_argument("ids", type=int, nargs="+")
    tags.set_defaults(run=_print_tags)

    camera = commands.add_parser("camera", help="Estimate camera intrinsics from printed checkerboard views")
    camera.add_argument("--images-dir", type=Path, required=True)
    camera.add_argument("--columns", type=int, required=True, help="Number of inner corner columns")
    camera.add_argument("--rows", type=int, required=True, help="Number of inner corner rows")
    camera.add_argument("--square-mm", type=float, required=True, help="Measured length of one printed square")
    camera.set_defaults(run=_calibrate_camera)

    args = parser.parse_args()
    try:
        args.run(args)
    except (OSError, ValueError, cv2.error) as exc:
        parser.exit(2, f"Calibration error: {exc}\n")


if __name__ == "__main__":
    main()
