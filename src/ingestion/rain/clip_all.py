"""
Clip GeoTIFF rasters to the geometries in a boundary dataset (e.g. a shapefile).
"""

from pathlib import Path

import fiona
import rasterio
from rasterio.mask import mask
from rasterio.warp import transform_geom
from setup_logging import setup_logging

logger = setup_logging()


def clip_rasters(
    tif_paths: list[str | Path],
    boundary_path: str | Path,
    output_dir: str | Path,
    prefix: str = "",
) -> list[Path]:
    """Clip each raster in tif_paths to the boundary geometries.

    Args:
        tif_paths: Rasters to clip.
        boundary_path: Boundary dataset readable by fiona (e.g. a .shp file).
        output_dir: Where clipped rasters are written. Must not be the
            directory the inputs are in unless a prefix is given, otherwise
            inputs would be overwritten.
        prefix: Prepended to each input filename to form the output filename.

    Returns:
        Paths of the clipped rasters, in the same order as tif_paths.
    """
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    with fiona.open(boundary_path, "r") as shp:
        shp_crs = shp.crs
        geometries = [feature["geometry"] for feature in shp]

    clipped_paths = []
    for tif_file in map(Path, tif_paths):
        out_file_path = output_path / f"{prefix}{tif_file.name}"
        if out_file_path.resolve() == tif_file.resolve():
            raise ValueError(f"Clipping {tif_file} would overwrite its input")

        with rasterio.open(tif_file) as src:
            # Reproject geometry if raster CRS differs from boundary CRS
            if src.crs != shp_crs:
                shapes = [transform_geom(shp_crs, src.crs, geom) for geom in geometries]
            else:
                shapes = geometries

            out_image, out_transform = mask(src, shapes, crop=True, all_touched=True)

            # Copy original profile (retains compression, predictor, nodata, etc.)
            out_meta = src.profile.copy()
            out_meta.update(
                {
                    "height": out_image.shape[1],
                    "width": out_image.shape[2],
                    "transform": out_transform,
                }
            )

        with rasterio.open(out_file_path, "w", **out_meta) as dest:
            dest.write(out_image)

        logger.info(f"Clipped {tif_file.name} -> {out_file_path}")
        clipped_paths.append(out_file_path)

    return clipped_paths


def clip_raster_dir(
    input_dir: str | Path,
    boundary_path: str | Path,
    output_dir: str | Path,
    prefix: str = "clipped_",
) -> list[Path]:
    """Clip every .tif in input_dir. See clip_rasters."""
    return clip_rasters(
        sorted(Path(input_dir).glob("*.tif")), boundary_path, output_dir, prefix
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--boundary-path", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--prefix", default="clipped_")
    args = parser.parse_args()

    clip_raster_dir(args.input_dir, args.boundary_path, args.output_dir, args.prefix)
