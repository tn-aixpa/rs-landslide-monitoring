from pathlib import Path

import fiona
import rasterio
from rasterio.mask import mask
from rasterio.warp import transform_geom


def batch_clip_rasters_fiona(input_dir: str, shapefile_path: str, output_dir: str):
    input_path = Path(input_dir)
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    
    # Read geometry and CRS using Fiona
    with fiona.open(shapefile_path, "r") as shp:
        shp_crs = shp.crs
        geometries = [feature["geometry"] for feature in shp]
    
    # Loop over all .tif files in directory
    for tif_file in input_path.glob("*.tif"):
        with rasterio.open(tif_file) as src:
            # Reproject geometry if raster CRS differs from shapefile CRS
            if src.crs != shp_crs:
                shapes = [
                    transform_geom(shp_crs, src.crs, geom)
                    for geom in geometries
                ]
            else:
                shapes = geometries
            
            # Clip raster using shapefile geometry
            out_image, out_transform = mask(src, shapes, crop=True, all_touched=True)
            
            # Copy original metadata profile (retains compression, predictor, nodata, etc.)
            out_meta = src.profile.copy()
            
            # Update dimensions and affine transform
            out_meta.update({
                "height": out_image.shape[1],
                "width": out_image.shape[2],
                "transform": out_transform
            })
            
            # Write clipped file
            out_file_path = output_path / f"clipped_{tif_file.name}"
            with rasterio.open(out_file_path, "w", **out_meta) as dest:
                dest.write(out_image)
                
            print(f"Successfully clipped: {tif_file.name} -> {out_file_path.name}")

# Usage Example
if __name__ == "__main__":
    batch_clip_rasters_fiona(
        input_dir="/home/jfleming/Documents/rs-landslide-monitoring/data2/output/interpolated_daily_output",
        shapefile_path="/home/jfleming/Downloads/shape (1)/shape/ammprv_v.shp",
        output_dir="/home/jfleming/Documents/rs-landslide-monitoring/data2/output/clipped"
    )