#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Fri Dec  1 17:53:21 2023

@author: lbergamasco
"""

import os,sys,gc
import torch
from data_loader.data_loaders import InSARDataLoader
from utae import UTAE
import numpy as np
import digitalhub as dh
import json
from osgeo import gdal, ogr, osr
from data_sampling import reproject_and_clip,get_extent,resize_array,normalize_in_range
import logging
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Set
import tempfile
from datetime import datetime
from utils.skd_handler import upload_artifact

gdal.UseExceptions()
ogr.UseExceptions()
osr.UseExceptions()

logger = logging.getLogger(__name__)

_DRIVER_BY_EXTENSION = {
    ".gpkg": "GPKG",
    ".shp": "ESRI Shapefile",
    ".geojson": "GeoJSON",
    ".json": "GeoJSON",
}


def _create_vector_datasource(path: str) -> ogr.DataSource:
    """Create a vector file, choosing the driver from the extension and replacing existing files."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in _DRIVER_BY_EXTENSION:
        raise ValueError(
            f"Unsupported extension '{ext}' for {path}. Use one of: {sorted(_DRIVER_BY_EXTENSION)}."
        )
    driver = ogr.GetDriverByName(_DRIVER_BY_EXTENSION[ext])
    if os.path.exists(path):
        driver.DeleteDataSource(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return driver.CreateDataSource(path)

def _layer_has_id(layer: ogr.Layer, id_field: str) -> bool:
    if layer.GetLayerDefn().GetFieldIndex(id_field) >= 0:
        return True
    fid_column = layer.GetFIDColumn()
    return bool(fid_column) and fid_column.lower() == id_field.lower()


def _feature_id(feat: ogr.Feature, layer: ogr.Layer, id_field: str) -> Optional[int]:
    """
    Restituisce l'identificativo di una feature, sia che sia memorizzato come campo
    normale sia che coincida con la colonna FID del layer (caso tipico di GeoJSON e
    GeoPackage creati da altri strumenti). None se assente o NULL.
    """
    idx = feat.GetFieldIndex(id_field)
    if idx >= 0:
        if feat.IsFieldSetAndNotNull(idx):
            return int(feat.GetField(idx))
        return None
    fid_column = layer.GetFIDColumn()
    if fid_column and fid_column.lower() == id_field.lower():
        return int(feat.GetFID())
    return None


def _describe_layer_ids(layer: ogr.Layer) -> str:
    defn = layer.GetLayerDefn()
    names = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
    return f"campi={names}, colonna FID={layer.GetFIDColumn() or '(nessuna)'}"

def _read_centroid_info(centroid_path: str, id_field: str) -> Tuple[Dict[int, Optional[int]], Set[str], str]:
    """Legge dal file dei centroidi: {FID: id}, nomi dei campi (minuscoli) e nome del driver."""
    ds = gdal.OpenEx(centroid_path, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        layer = ds.GetLayer(0)
        if not _layer_has_id(layer, id_field):
            raise ValueError(
                f"Campo '{id_field}' non trovato in {centroid_path} ({_describe_layer_ids(layer)})."
            )
        defn = layer.GetLayerDefn()
        existing = {defn.GetFieldDefn(i).GetName().lower() for i in range(defn.GetFieldCount())}
        id_by_fid = {f.GetFID(): _feature_id(f, layer, id_field) for f in layer}
        return id_by_fid, existing, ds.GetDriver().ShortName
    finally:
        ds = None

def _rasterize_polygon_ids(
    polygon_path: str,
    id_field: str,
    height: int,
    width: int,
    geo_transform: Sequence[float],
    projection: Optional[str],
    all_touched: bool,
) -> Tuple[np.ndarray, Set[int]]:
    """
    Rasterizza gli id dei poligoni sulla griglia della serie. I poligoni vengono prima
    copiati in un layer in memoria con un campo intero dedicato: la rasterizzazione non
    dipende cosi' da come l'id e' memorizzato nel file originale (campo o FID) e la
    riproiezione, se serve, avviene sulle geometrie senza passare da VectorTranslate.
    """
    dst_srs = None
    if projection:
        dst_srs = osr.SpatialReference()
        dst_srs.SetFromUserInput(projection)
        dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    poly_ds = gdal.OpenEx(polygon_path, gdal.OF_VECTOR | gdal.OF_READONLY)
    mem_vector = label_ds = None
    try:
        layer = poly_ds.GetLayer(0)
        if not _layer_has_id(layer, id_field):
            raise ValueError(
                f"Campo '{id_field}' non trovato in {polygon_path} ({_describe_layer_ids(layer)})."
            )

        transform = None
        poly_srs = layer.GetSpatialRef()
        if dst_srs is not None and poly_srs is not None:
            poly_srs = poly_srs.Clone()
            poly_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            if not poly_srs.IsSame(dst_srs):
                logger.info("Riproiezione dei poligoni nel CRS della serie temporale.")
                transform = osr.CoordinateTransformation(poly_srs, dst_srs)
        elif dst_srs is not None:
            logger.warning("I poligoni non hanno un CRS: si assume che siano nel CRS della serie temporale.")

        mem_driver = ogr.GetDriverByName("Memory") or ogr.GetDriverByName("MEM")
        mem_vector = mem_driver.CreateDataSource("")
        mem_layer = mem_vector.CreateLayer("polygons", srs=dst_srs, geom_type=ogr.wkbUnknown)
        mem_layer.CreateField(ogr.FieldDefn("pid_tmp", ogr.OFTInteger64))

        polygon_ids: Set[int] = set()
        for feat in layer:
            pid = _feature_id(feat, layer, id_field)
            geom = feat.GetGeometryRef()
            if pid is None or geom is None or geom.IsEmpty():
                continue
            geom = geom.Clone()
            if transform is not None:
                geom.Transform(transform)
            out = ogr.Feature(mem_layer.GetLayerDefn())
            out.SetGeometry(geom)
            out.SetField("pid_tmp", pid)
            mem_layer.CreateFeature(out)
            polygon_ids.add(pid)

        if 0 in polygon_ids:
            raise ValueError("Il valore 0 non e' ammesso come id dei poligoni (e' riservato allo sfondo).")
        if not polygon_ids:
            raise ValueError(f"Nessun poligono con id valido in {polygon_path}.")

        label_ds = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_Int32)
        label_ds.SetGeoTransform(tuple(geo_transform))
        if dst_srs is not None:
            label_ds.SetProjection(dst_srs.ExportToWkt())
        options = ["ATTRIBUTE=pid_tmp"]
        if all_touched:
            options.append("ALL_TOUCHED=TRUE")
        gdal.RasterizeLayer(label_ds, [1], mem_layer, options=options)
        labels = label_ds.GetRasterBand(1).ReadAsArray().ravel()
        return labels, polygon_ids
    finally:
        label_ds = None
        mem_vector = None
        poly_ds = None

def _mean_per_polygon(
    series: np.ndarray, labels: np.ndarray, nodata: Optional[float]
) -> Tuple[Dict[int, int], np.ndarray]:
    """Media per poligono e per istante, senza cicli sui poligoni. Restituisce ({id: colonna}, medie[T, N])."""
    pixel_idx = np.flatnonzero(labels)
    if pixel_idx.size == 0:
        raise ValueError(
            "Nessun pixel della serie cade dentro i poligoni: controllare geo_transform e projection."
        )
    unique_ids, poly_idx = np.unique(labels[pixel_idx], return_inverse=True)
    poly_idx = poly_idx.ravel()
    n_poly = unique_ids.size
    col_of_id = {int(i): k for k, i in enumerate(unique_ids)}

    n_t = series.shape[0]
    means = np.full((n_t, n_poly), np.nan, dtype=np.float64)
    for t in range(n_t):
        values = series[t].ravel()[pixel_idx].astype(np.float64)
        valid = np.isfinite(values)
        if nodata is not None:
            valid &= values != nodata
        counts = np.bincount(poly_idx[valid], minlength=n_poly)
        sums = np.bincount(poly_idx[valid], weights=values[valid], minlength=n_poly)
        np.divide(sums, counts, out=means[t], where=counts > 0)
    return col_of_id, means


def _set_means(feat: ogr.Feature, field_names: Sequence[str], means: np.ndarray, col: Optional[int]) -> None:
    for t, name in enumerate(field_names):
        value = means[t, col] if col is not None else np.nan
        if np.isnan(value):
            feat.SetFieldNull(name)
        else:
            feat.SetField(name, float(value))


def _write_in_place(
    path: str,
    id_by_fid: Dict[int, Optional[int]],
    field_names: Sequence[str],
    means: np.ndarray,
    col_of_id: Dict[int, int],
) -> int:
    """Aggiunge i campi al file esistente. Gli id arrivano da id_by_fid, non da GetField."""
    ds = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_UPDATE)
    n_without_polygon = 0
    try:
        layer = ds.GetLayer(0)
        if not layer.TestCapability(ogr.OLCCreateField):
            raise RuntimeError(
                f"Il driver {ds.GetDriver().ShortName} non puo' aggiungere campi a un file esistente: "
                "usare .gpkg o .shp oppure indicare output_path."
            )
        for name in field_names:
            layer.CreateField(ogr.FieldDefn(name, ogr.OFTReal))

        use_transaction = ds.TestCapability(ogr.ODsCTransactions)
        if use_transaction:
            ds.StartTransaction()
        for fid, pid in id_by_fid.items():
            feat = layer.GetFeature(fid)
            col = col_of_id.get(pid) if pid is not None else None
            if col is None:
                n_without_polygon += 1
            _set_means(feat, field_names, means, col)
            layer.SetFeature(feat)
        if use_transaction:
            ds.CommitTransaction()
    finally:
        ds = None  # chiude il dataset e scrive i dati su disco
    return n_without_polygon


def _write_copy(
    centroid_path: str,
    output_path: str,
    driver_name: str,
    id_field: str,
    id_by_fid: Dict[int, Optional[int]],
    field_names: Sequence[str],
    means: np.ndarray,
    col_of_id: Dict[int, int],
) -> int:
    """
    Crea output_path con schema esplicito: campi originali + campi nuovi. Se l'id nel file
    originale era solo la colonna FID, viene scritto come campo intero normale, cosi'
    che i passi successivi lo possano leggere con GetField.
    """
    src_ds = gdal.OpenEx(centroid_path, gdal.OF_VECTOR | gdal.OF_READONLY)
    dst_ds = None
    n_without_polygon = 0
    try:
        src_layer = src_ds.GetLayer(0)
        src_defn = src_layer.GetLayerDefn()

        driver = ogr.GetDriverByName(driver_name)
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        if os.path.exists(output_path):
            driver.DeleteDataSource(output_path)
        dst_ds = driver.CreateDataSource(output_path)
        dst_layer = dst_ds.CreateLayer(
            src_layer.GetName(), srs=src_layer.GetSpatialRef(), geom_type=src_defn.GetGeomType()
        )

        for i in range(src_defn.GetFieldCount()):
            dst_layer.CreateField(src_defn.GetFieldDefn(i))
        id_is_regular_field = src_defn.GetFieldIndex(id_field) >= 0
        if not id_is_regular_field:
            dst_layer.CreateField(ogr.FieldDefn(id_field, ogr.OFTInteger64))
        for name in field_names:
            dst_layer.CreateField(ogr.FieldDefn(name, ogr.OFTReal))
        dst_defn = dst_layer.GetLayerDefn()

        use_transaction = dst_ds.TestCapability(ogr.ODsCTransactions)
        if use_transaction:
            dst_ds.StartTransaction()
        for src_feat in src_layer:
            pid = id_by_fid.get(src_feat.GetFID())
            col = col_of_id.get(pid) if pid is not None else None
            if col is None:
                n_without_polygon += 1
            dst_feat = ogr.Feature(dst_defn)
            dst_feat.SetFrom(src_feat)  # geometria e campi con lo stesso nome
            if not id_is_regular_field and pid is not None:
                dst_feat.SetField(id_field, pid)
            _set_means(dst_feat, field_names, means, col)
            dst_layer.CreateFeature(dst_feat)
        if use_transaction:
            dst_ds.CommitTransaction()
    finally:
        dst_ds = None  # chiude il dataset e scrive i dati su disco
        src_ds = None
    return n_without_polygon

def mask_to_vectors(
    mask: np.ndarray,
    geo_transform: Sequence[float],
    projection: Optional[str],
    polygon_path: str,
    centroid_path: str,
    connectedness: int = 4,
    min_area: Optional[float] = None,
    point_on_surface: bool = False,
) -> Tuple[str, str]:
    """
    Convert a binary mask (0/1) into a polygon vector file and a point vector file
    containing one point per polygon (at its centroid).

    Parameters
    ----------
    mask : np.ndarray
        2D array with values 0 and 1 (bool is also accepted). Pixels equal to 1
        are vectorized, pixels equal to 0 are background.
    geo_transform : sequence of 6 floats
        GDAL geotransform of the mask, e.g. from ds.GetGeoTransform().
    projection : str or None
        CRS of the mask (WKT, "EPSG:25832", PROJ string). If None, the output
        files have no CRS.
    polygon_path : str
        Output polygon file (.gpkg, .shp, .geojson).
    centroid_path : str
        Output point file (.gpkg, .shp, .geojson).
    connectedness : {4, 8}, optional
        Pixel connectivity used to group pixels into polygons (default 4:
        pixels touching only at a corner become separate polygons).
    min_area : float, optional
        Polygons with an area smaller than this value (in CRS units squared)
        are discarded from both outputs.
    point_on_surface : bool, optional
        If True, the point is guaranteed to lie inside the polygon
        (GEOS PointOnSurface) instead of being the true centroid. Useful for
        concave or ring-shaped polygons, whose centroid can fall outside.

    Returns
    -------
    (polygon_path, centroid_path)
        Both files have the fields 'id' (same value in the two files) and
        'area' (polygon area in CRS units squared).
    """
    if mask.ndim != 2:
        raise ValueError(f"Expected a 2D array, got {mask.ndim} dimensions.")
    if mask.size == 0:
        raise ValueError("The mask is empty.")
    if not np.isin(mask, (0, 1)).all():
        raise ValueError("The mask must contain only the values 0 and 1 (no NaN or other values).")
    if len(geo_transform) != 6:
        raise ValueError("geo_transform must contain 6 values.")
    if connectedness not in (4, 8):
        raise ValueError("connectedness must be 4 or 8.")

    height, width = mask.shape
    srs = None
    if projection:
        srs = osr.SpatialReference()
        srs.SetFromUserInput(projection)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    # In-memory raster holding the mask
    mem_raster = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_Byte)
    mem_raster.SetGeoTransform(tuple(geo_transform))
    if srs is not None:
        mem_raster.SetProjection(srs.ExportToWkt())
    band = mem_raster.GetRasterBand(1)
    band.WriteArray(mask.astype(np.uint8))

    # Intermediate in-memory layer filled by Polygonize
    mem_driver = ogr.GetDriverByName("Memory") or ogr.GetDriverByName("MEM")
    mem_vector = mem_driver.CreateDataSource("")
    poly_ds = point_ds = None
    try:
        mem_layer = mem_vector.CreateLayer("tmp", srs=srs, geom_type=ogr.wkbPolygon)
        mem_layer.CreateField(ogr.FieldDefn("value", ogr.OFTInteger))

        # The band is also used as mask: only pixels != 0 (i.e. the 1s) are vectorized
        options = ["8CONNECTED=8"] if connectedness == 8 else []
        gdal.Polygonize(band, band, mem_layer, 0, options)

        poly_ds = _create_vector_datasource(polygon_path)
        point_ds = _create_vector_datasource(centroid_path)
        poly_layer = poly_ds.CreateLayer("polygons", srs=srs, geom_type=ogr.wkbPolygon)
        point_layer = point_ds.CreateLayer("centroids", srs=srs, geom_type=ogr.wkbPoint)
        for lyr in (poly_layer, point_layer):
            lyr.CreateField(ogr.FieldDefn("id", ogr.OFTInteger))
            lyr.CreateField(ogr.FieldDefn("area", ogr.OFTReal))

        n_written = 0
        poly_layer.StartTransaction()
        point_layer.StartTransaction()
        for feat in mem_layer:
            geom = feat.GetGeometryRef()
            area = geom.GetArea()
            if min_area is not None and area < min_area:
                continue
            n_written += 1

            poly_feat = ogr.Feature(poly_layer.GetLayerDefn())
            poly_feat.SetGeometry(geom)
            poly_feat.SetField("id", n_written)
            poly_feat.SetField("area", area)
            poly_layer.CreateFeature(poly_feat)

            point_geom = geom.PointOnSurface() if point_on_surface else geom.Centroid()
            point_feat = ogr.Feature(point_layer.GetLayerDefn())
            point_feat.SetGeometry(point_geom)
            point_feat.SetField("id", n_written)
            point_feat.SetField("area", area)
            point_layer.CreateFeature(point_feat)
        poly_layer.CommitTransaction()
        point_layer.CommitTransaction()

        if n_written == 0:
            logger.warning("No polygons found in the mask: the output files are empty.")
            return None, None
        else:
            logger.info("Written %d polygons to %s and %d points to %s.",
                        n_written, polygon_path, n_written, centroid_path)
    finally:
        # Close datasets to flush data to disk
        poly_ds = point_ds = None
        mem_vector = None
        mem_raster = None

    return polygon_path, centroid_path

def add_polygon_time_series_means(
    polygon_path: str,
    centroid_path: str,
    series: np.ndarray,
    geo_transform: Sequence[float],
    projection: Optional[str],
    output_path: Optional[str] = None,
    id_field: str = "id",
    field_names: Optional[Sequence[str]] = None,
    nodata: Optional[float] = None,
    all_touched: bool = False,
) -> str:
    """
    Per ogni poligono calcola la media di ciascuna immagine della serie temporale
    dentro il poligono e la scrive come campo nel centroide corrispondente.

    Parameters
    ----------
    polygon_path, centroid_path : str
        File generati da mask_to_vectors (.gpkg, .shp o .geojson). Il campo id_field
        puo' essere un campo normale oppure la colonna FID del layer.
    series : np.ndarray
        Serie temporale con forma (T, H, W).
    geo_transform, projection :
        Georeferenziazione delle immagini (stessa griglia per tutte).
    output_path : str, optional
        Se indicato, il file dei centroidi viene copiato qui con i nuovi campi; se None
        viene modificato centroid_path (solo per driver che permettono di aggiungere campi).
    id_field : str
        Campo che lega poligoni e centroidi (default "id"), intero e diverso da 0.
    field_names : sequence of str, optional
        Nomi dei T nuovi campi (default "mean_0", "mean_1", ...). Per .shp max 10 caratteri.
    nodata : float, optional
        Valore da ignorare nelle immagini, oltre a NaN/inf.
    all_touched : bool
        Se True un pixel e' assegnato al poligono quando lo tocca, non solo se il centro e' dentro.

    Returns
    -------
    str
        Path del file dei centroidi con i nuovi campi (NULL dove non ci sono pixel validi).
    """
    # --- Validazione ----------------------------------------------------------------
    if not isinstance(series, np.ndarray) or series.ndim != 3:
        raise ValueError("series deve essere un array numpy con forma (T, H, W).")
    n_t, height, width = series.shape
    if n_t == 0 or height == 0 or width == 0:
        raise ValueError("series e' vuota.")
    if len(geo_transform) != 6:
        raise ValueError("geo_transform deve contenere 6 valori.")
    if geo_transform[2] != 0 or geo_transform[4] != 0:
        raise ValueError("Geotransform ruotati non supportati.")

    if field_names is None:
        pad = len(str(n_t - 1))
        field_names = [f"mean_{i:0{pad}d}" for i in range(n_t)]
    field_names = list(field_names)
    if len(field_names) != n_t:
        raise ValueError(f"field_names ha {len(field_names)} elementi ma la serie ha T={n_t} immagini.")
    if len({n.lower() for n in field_names}) != n_t or any(not n for n in field_names):
        raise ValueError("field_names deve contenere nomi non vuoti e univoci (senza distinzione tra maiuscole e minuscole).")

    id_by_fid, existing_fields, source_driver = _read_centroid_info(centroid_path, id_field)
    clashes = [n for n in field_names if n.lower() in existing_fields]
    if clashes:
        raise ValueError(f"Nomi di campo gia' presenti in {centroid_path}: {clashes}.")

    in_place = output_path is None or os.path.abspath(output_path) == os.path.abspath(centroid_path)
    if in_place:
        target_path, target_driver = centroid_path, source_driver
    else:
        ext = os.path.splitext(output_path)[1].lower()
        if ext not in _DRIVER_BY_EXTENSION:
            raise ValueError(f"Estensione '{ext}' non supportata per {output_path}.")
        target_path, target_driver = output_path, _DRIVER_BY_EXTENSION[ext]
    if target_driver == "ESRI Shapefile":
        too_long = [n for n in field_names if len(n) > 10]
        if too_long:
            raise ValueError(f"I nomi dei campi di uno Shapefile possono avere al massimo 10 caratteri: {too_long}.")

    # --- Calcolo --------------------------------------------------------------------
    labels, polygon_ids = _rasterize_polygon_ids(
        polygon_path, id_field, height, width, geo_transform, projection, all_touched
    )
    col_of_id, means = _mean_per_polygon(series, labels, nodata)

    missing = polygon_ids - set(col_of_id)
    if missing:
        logger.warning(
            "%d poligono/i non contengono nessun pixel della serie e avranno valori NULL "
            "(provare all_touched=True o controllare la griglia): id %s",
            len(missing), sorted(missing)[:10],
        )

    # --- Scrittura ------------------------------------------------------------------
    if in_place:
        n_without_polygon = _write_in_place(target_path, id_by_fid, field_names, means, col_of_id)
    else:
        n_without_polygon = _write_copy(
            centroid_path, target_path, target_driver, id_field, id_by_fid, field_names, means, col_of_id
        )

    if n_without_polygon:
        logger.warning("%d centroide/i senza poligono corrispondente: campi impostati a NULL.", n_without_polygon)
    logger.info("Aggiunti %d campi a %d centroidi in %s.", n_t, len(id_by_fid), target_path)
    return target_path


def _round_coords(coords, decimals: Optional[int]):
    """Arrotonda ricorsivamente le coordinate di una geometria GeoJSON."""
    if decimals is None:
        return coords
    if isinstance(coords, (list, tuple)):
        return [_round_coords(c, decimals) for c in coords]
    return round(float(coords), decimals)


def _geometry_to_geojson(geom: ogr.Geometry, decimals: Optional[int]) -> dict:
    geojson = json.loads(geom.ExportToJson())
    geojson["coordinates"] = _round_coords(geojson["coordinates"], decimals)
    return geojson


def _read_points_with_means(path: str, id_field: str, field_names: Sequence[str],
                            coord_decimals: Optional[int]) -> Dict[int, Tuple[dict, np.ndarray]]:
    """Legge un file di centroidi e restituisce {id: (punto GeoJSON, medie[T])}."""
    result = {}
    ds = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        layer = ds.GetLayer(0)
        for feat in layer:
            pid = _feature_id(feat, layer, id_field)
            if pid is None:
                continue
            values = np.array(
                [feat.GetField(n) if feat.IsFieldSetAndNotNull(n) else np.nan for n in field_names],
                dtype=np.float64,
            )
            result[pid] = (_geometry_to_geojson(feat.GetGeometryRef(), coord_decimals), values)
    finally:
        ds = None
    return result


def _read_polygons(path: str, id_field: str, coord_decimals: Optional[int]) -> Dict[int, dict]:
    """Legge il file dei poligoni e restituisce {id: poligono GeoJSON}."""
    result = {}
    ds = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        layer = ds.GetLayer(0)
        for feat in layer:
            pid = _feature_id(feat, layer, id_field)
            if pid is None:
                continue
            result[pid] = _geometry_to_geojson(feat.GetGeometryRef(), coord_decimals)
    finally:
        ds = None
    return result


def _read_polygons(path: str, id_field: str, coord_decimals: Optional[int]) -> Dict[int, dict]:
    """Legge il file dei poligoni e restituisce {id: poligono GeoJSON}."""
    result = {}
    ds = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY)
    try:
        for feat in ds.GetLayer(0):
            result[int(feat.GetField(id_field))] = _geometry_to_geojson(
                feat.GetGeometryRef(), coord_decimals
            )
    finally:
        ds = None
    return result


def _linear_velocity(years: np.ndarray, values: np.ndarray) -> Optional[float]:
    """Velocita' media mensile (unità / mese), ignorando i NaN."""
    valid = np.isfinite(values)
    if valid.sum() < 2 or np.ptp(years[valid]) == 0:
        return None
    return float(np.sum(values[valid])/(valid.sum()*4))#(np.polyfit(years[valid], values[valid], 1)[0])


def build_displacement_points(
    polygon_path: str,
    centroid_path: str,
    vertical_series: np.ndarray,
    ew_series: np.ndarray,
    dates: Sequence[str],
    geo_transform: Sequence[float],
    projection: Optional[str],
    output_path: str,
    name: Optional[str] = None,
    vertical_unit: str = "mm",
    ew_unit: str = "mm",
    vertical_scale: float = 1.0,
    ew_scale: float = 1.0,
    area_ids: Optional[Mapping[int, int]] = None,
    id_field: str = "id",
    nodata: Optional[float] = None,
    all_touched: bool = False,
    date_format: str = "%Y%m%d",
    decimals: Optional[int] = 3,
    coord_decimals: Optional[int] = 6,
    include_crs: bool = False,
    indent: Optional[int] = 2,
) -> str:
    """
    Crea un file GeoJSON puntuale con la serie temporale di spostamento verticale ed
    est-ovest per ogni poligono trovato da mask_to_vectors.

    Per ogni poligono vengono scritte due feature (component "vertical" ed "ew"), nel
    punto del baricentro, con le proprietà: fid, area_id, component, unit,
    mean_velocity, un campo per ogni data e geometry (poligono in formato GeoJSON).

    Parameters
    ----------
    polygon_path, centroid_path : str
        File generati da mask_to_vectors.
    vertical_series, ew_series : np.ndarray
        Serie temporali con forma (T, H, W), sulla stessa griglia.
    dates : sequence of str
        T date, una per immagine (es. "20190102"). Diventano i nomi dei campi.
    geo_transform, projection :
        Georeferenziazione delle serie (come per add_polygon_time_series_means).
    output_path : str
        File GeoJSON di output.
    name : str, optional
        Nome della FeatureCollection (default: nome del file di output).
    vertical_unit, ew_unit : str
        Unità scritte nel campo "unit".
    vertical_scale, ew_scale : float
        Fattori moltiplicativi applicati alle medie, per convertire le unità dei dati
        in quelle dichiarate (es. dati in metri e unit "cm" -> scale 100).
    area_ids : mapping, optional
        {fid del poligono: area_id}. Se None, area_id coincide con fid.
    id_field : str
        Campo che lega poligoni e centroidi (default "id").
    nodata : float, optional
        Valore da ignorare nelle immagini (oltre a NaN/inf).
    all_touched : bool
        Vedi add_polygon_time_series_means.
    date_format : str
        Formato di parsing di `dates`, usato per calcolare mean_velocity.
    decimals : int or None
        Cifre decimali per spostamenti e velocità (None = nessun arrotondamento).
    coord_decimals : int or None
        Cifre decimali per le coordinate.
    include_crs : bool
        Se True aggiunge il membro "crs" (urn OGC) quando il CRS ha un codice EPSG.
    indent : int or None
        Indentazione del JSON (None = file compatto, più leggero).

    Returns
    -------
    str
        Path del file GeoJSON creato.

    Notes
    -----
    mean_velocity è la pendenza della retta di regressione lineare (minimi quadrati)
    degli spostamenti rispetto al tempo, espressa in unità/anno (unit / year).
    """
    # --- Validazione ---------------------------------------------------------------
    for label, arr in (("vertical_series", vertical_series), ("ew_series", ew_series)):
        if not isinstance(arr, np.ndarray) or arr.ndim != 3:
            raise ValueError(f"{label} deve essere un array numpy con forma (T, H, W).")
    if vertical_series.shape != ew_series.shape:
        raise ValueError(
            f"vertical_series {vertical_series.shape} ed ew_series {ew_series.shape} "
            "devono avere la stessa forma."
        )
    n_t = vertical_series.shape[0]
    dates = [str(d) for d in dates]
    if len(dates) != n_t:
        raise ValueError(f"dates contiene {len(dates)} elementi ma la serie ha T={n_t} immagini.")
    if len(set(dates)) != n_t:
        raise ValueError("dates contiene valori duplicati.")
    try:
        parsed = [datetime.strptime(d, date_format) for d in dates]
    except ValueError as exc:
        raise ValueError(f"Data non valida rispetto al formato '{date_format}': {exc}") from exc
    t0 = min(parsed)
    years = np.array([(d - t0).days / 365.25 for d in parsed])

    components = [
        ("vertical", vertical_series, vertical_unit, float(vertical_scale)),
        ("ew", ew_series, ew_unit, float(ew_scale)),
    ]

    # --- Medie per poligono (riuso di add_polygon_time_series_means) ---------------
    internal_names = [f"t{i}" for i in range(n_t)]
    means_by_comp: Dict[str, Dict[int, Tuple[dict, np.ndarray]]] = {}
    with tempfile.TemporaryDirectory() as tmp_dir:
        for comp, series, _, _ in components:
            tmp_path = os.path.join(tmp_dir, f"{comp}.gpkg")
            add_polygon_time_series_means(
                polygon_path, centroid_path, series, geo_transform, projection,
                output_path=tmp_path, field_names=internal_names,
                nodata=nodata, all_touched=all_touched,
            )
            means_by_comp[comp] = _read_points_with_means(
                tmp_path, id_field, internal_names, coord_decimals
            )

    polygons = _read_polygons(polygon_path, id_field, coord_decimals)
    points = {pid: pt for pid, (pt, _) in means_by_comp["vertical"].items()}

    missing = sorted(set(polygons) - set(points))
    if missing:
        logger.warning("%d poligoni senza centroide corrispondente, ignorati: %s", len(missing), missing[:10])

    def _clean(value: Optional[float]) -> Optional[float]:
        if value is None or not np.isfinite(value):
            return None
        return round(float(value), decimals) if decimals is not None else float(value)

    # --- Costruzione delle feature -------------------------------------------------
    features: List[dict] = []
    for fid in sorted(set(polygons) & set(points)):
        for comp, _, unit, scale in components:
            values = means_by_comp[comp][fid][1] * scale
            props = {
                "fid": fid,
                "area_id": int(area_ids.get(fid, fid)) if area_ids else fid,
                "component": comp,
                "unit": unit,
                "mean_velocity": _clean(_linear_velocity(years, values)),
            }
            for date, value in zip(dates, values):
                props[date] = _clean(value)
            props["geometry"] = polygons[fid]

            features.append({
                "type": "Feature",
                "id": f"area_{fid}_{comp}",
                "geometry": points[fid],
                "properties": props,
            })

    collection = {
        "type": "FeatureCollection",
        "name": name or os.path.splitext(os.path.basename(output_path))[0],
    }
    if include_crs:
        if projection:
            srs = osr.SpatialReference()
            srs.SetFromUserInput(projection)
            code, authority = srs.GetAuthorityCode(None), srs.GetAuthorityName(None)
            if code and authority:
                collection["crs"] = {
                    "type": "name",
                    "properties": {"name": f"urn:ogc:def:crs:{authority}::{code}"},
                }
            else:
                logger.warning("Il CRS non ha un codice di autorità: membro 'crs' non scritto.")
        else:
            logger.warning("projection è None: membro 'crs' non scritto.")
    collection["features"] = features

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(collection, f, indent=indent, allow_nan=False)

    logger.info("Scritte %d feature (%d aree) in %s.", len(features), len(features) // 2, output_path)
    return output_path

def _configure_logging() -> None:
    """Configura un logger unico (console) invece di alternare print()/logging.

    Stessa funzione usata in job_insar_preprocessing.py, per avere un formato di log
    coerente in tutta la pipeline.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d [%(threadName)s] %(levelname)-5s %(name)s.%(funcName)s - %(message)s",
        datefmt="%d-%m-%Y %H:%M:%S",
    ))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

def _load_json_argument(raw_arg: str) -> dict:
    """
    Effettua il parsing del parametro JSON passato da linea di comando.

    Prova prima un parsing diretto (JSON valido con virgolette doppie); solo se
    fallisce ricorre alla sostituzione ' -> " usata dal chiamante legacy, loggando
    un warning perché questa sostituzione può corrompere valori contenenti apostrofi.
    """
    try:
        return json.loads(raw_arg)
    except json.JSONDecodeError:
        logger.warning(
            "Argomento JSON non valido con virgolette standard: applico fallback "
            "sostituendo apici singoli con doppi (rischio di corruzione se un valore "
            "contiene un apostrofo)."
        )
        return json.loads(raw_arg.replace("'", "\""))

def _require(json_input: dict, key: str) -> str:
    value = json_input.get(key)
    if not value:
        raise ValueError(f"Parametro obbligatorio mancante o vuoto nell'input JSON: '{key}'.")
    return value

def dataset_from_image(image, patch_size, n_step_h, n_step_w, step=44):
    """
    image: (T, C, H, W)
    patch_size: size of each patch (square)
    step: step size for patching (default is equal to patch_size for non-overlapping patches)
    returns: (N, T, C, patch_size, patch_size) where N is the number of patches
    """
    #n_step_h = image.shape[2]//mini((image.shape[2]-patch_size)//step)+1
    #n_step_w = ((image.shape[3]-patch_size)//step)+1
    output = np.zeros([n_step_h*n_step_w,image.shape[0],image.shape[1],patch_size,patch_size], dtype=np.float32)
    k=0
    for i in range(n_step_h):
        for j in range(n_step_w):
            output[k] = image[:,:,(i*step):(i*step)+patch_size,(j*step):(j*step)+patch_size]
            k+=1
    return output


def reconstruct_from_patches(patches, full_size=(770,770), patch_size=22):
    """
    patches: (N, T, C, ph, pw) where N = n_patches_h * n_patches_w
    full_size: (H, W)
    patch_size: size of each patch (square)
    returns: (T, C, H, W)
    """
    H, W = full_size
    ph = pw = patch_size
    n_patches_h = H // ph
    n_patches_w = W // pw
    C = patches.shape[2]
    T = patches.shape[1]

    image = np.zeros((T, C, H, W), dtype=patches.dtype)

    idx = 0
    for i in range(n_patches_h):
        for j in range(n_patches_w):
            image[:,:,i*ph:(i+1)*ph, j*pw:(j+1)*pw] = patches[idx]
            idx += 1
    return image

def main(config):

    model_name = _require(config,"model_name")
    batch_size = int(_require(config,"batch_size"))
    comp_thresh = _require(config,"compute_threshold").lower() == 'true'
    patch_size = int(_require(config,"patch_size"))
    th = config.get("th") or None
    if th is not None:
        th = float(th)

    maindir = "."
    data_folder = "data"
    output_folder = "output"
    input_folder = "input"

    if "PROJECT_NAME" not in os.environ:
        raise EnvironmentError("Variabile d'ambiente 'PROJECT_NAME' non impostata.")
    proj_name = os.environ["PROJECT_NAME"]

    data_path = os.path.join(maindir, data_folder, input_folder)
    result_path = os.path.join(maindir, data_folder, output_folder)
    dataset_folder = os.path.join(data_path, "dataset")
    feature_folder = os.path.join(data_path, "features")
    rainfall_map_folder = os.path.join(data_path, "rainfall_map")
    inference_dataset_folder = os.path.join(data_path, "inference_dataset")
    checkpoint_model_folder = os.path.join(data_path,"model")

    for folder in (data_path, result_path, feature_folder, rainfall_map_folder,dataset_folder,inference_dataset_folder):
        os.makedirs(folder, exist_ok=True)

    logger.info("Scaricamento artefatti")

    proj = dh.get_or_create_project(proj_name)
    feature_artifact = proj.get_artifact("03_features")
    feature_path = feature_artifact.download(feature_folder, overwrite=True)
    rainfal_map_artifact = proj.get_artifact("rainfall_maps")
    rainfall_map_path = rainfal_map_artifact.download(rainfall_map_folder, overwrite=True)

    list_feature_path = sorted(os.listdir(feature_path))
    start_date = list_feature_path[0][:8]
    end_date = list_feature_path[-1][-8:]
    ds = gdal.Open(os.path.join(feature_path,list_feature_path[0],"somma_cumulata_spostamento_verticale.tif"),gdal.GA_ReadOnly)
    rows = ds.RasterYSize
    cols = ds.RasterXSize
    gt = ds.GetGeoTransform()
    projection = ds.GetProjection()
    ds = None

    logger.info("Caricamento rainfall map")
    rainmaps_list = sorted([file for file in os.listdir(rainfall_map_path)])
    rainmaps= np.zeros([len(rainmaps_list),rows,cols],dtype=np.float32)
    for i, rainmap_file in enumerate(sorted(rainmaps_list)):
        rm_file = os.path.join(rainfall_map_path,rainmap_file)
        reproj_rm_file = reproject_and_clip(rm_file, os.path.join(rainfall_map_path,f"reproj_{rainmap_file}"), 
                                            target_resolution=(abs(gt[1]),abs(gt[5])),
                                            target_extent=get_extent(os.path.join(feature_path,list_feature_path[0],
                                                                                    "somma_cumulata_spostamento_verticale.tif")))
        ds = gdal.Open(reproj_rm_file,gdal.GA_ReadOnly)
        rainmaps[i,] += ds.GetRasterBand(1).ReadAsArray()
        ds = None

    logger.info("Merge dati")    
    imageTS = np.zeros([len(list_feature_path),3,rows,cols],np.float32)

    for i, path in enumerate(list_feature_path):
        f_path = os.path.join(feature_path,path)
        vertical_displ_sum_ds = gdal.Open(os.path.join(f_path,"somma_cumulata_spostamento_verticale.tif"), gdal.GA_ReadOnly)
        imageTS[i,0,:,:] = resize_array(vertical_displ_sum_ds.GetRasterBand(1).ReadAsArray(),(rows,cols))
        vertical_displ_sum_ds = None

        horizontal_displ_sum_ds = gdal.Open(os.path.join(f_path,"somma_cumulata_spostamento_orizzontale.tif"), gdal.GA_ReadOnly)
        imageTS[i,1,:,:] = resize_array(horizontal_displ_sum_ds.GetRasterBand(1).ReadAsArray(),(rows,cols))
        horizontal_displ_sum_ds = None
    imageTS[:,2,:,:] = np.copy(rainmaps)
    # print(f"Spostamento verticale range valori: {np.nanmin(imageTS[:,0,:,:])}-{np.nanmax(imageTS[:,0,:,:])}")
    # print(f"Spostamento orizzontale range valori: {np.nanmin(imageTS[:,1,:,:])}-{np.nanmax(imageTS[:,1,:,:])}")
    input_image = np.copy(imageTS)
    del rainmaps
    logger.info("Normalizzazione")
    #normalization
    input_image[:,0,:,:] = normalize_in_range(input_image[:,0,:,:],feat_range=[-0.55,0.55], min_value=-1, max_value=1)
    input_image[:,1,:,:] = normalize_in_range(input_image[:,1,:,:],feat_range=[-0.55,0.55], min_value=-1, max_value=1)
    input_image[:,2,:,:] = normalize_in_range(input_image[:,2,:,:],feat_range=[0,800], min_value=0, max_value=1)
    
    #recover in_channels
    in_channels = input_image.shape[1]

    # build model architecture
    model = UTAE(in_channels=in_channels,out_conv=[32,in_channels])

    logger.info('Loading checkpoint: {} ...'.format(model_name))

    # loading on CPU-only machine
    n_gpu = 1
    cp = proj.get_model("AD-model")
    #checkpoint.spec.parameters
    cp.download(checkpoint_model_folder, overwrite=True)
    checkpoint = torch.load(os.path.join(checkpoint_model_folder,model_name), map_location=torch.device('cpu'), weights_only=False)
    #state_dict = checkpoint['state_dict']
    if n_gpu > 1:
        model = torch.nn.DataParallel(model)
    model.load_state_dict(checkpoint)

    # prepare model for testing
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    model = model.to(device)
    model.eval()

    if comp_thresh:
        logger.info("Calcolo soglie per anomaly detection")
        dataset_artifact = proj.get_artifact("Dataset")
        dataset_path = dataset_artifact.download(dataset_folder,overwrite=True)
        data_loader = InSARDataLoader(os.path.join(dataset_path,"training"), batch_size=batch_size,
                                  shuffle=False, num_workers=8,augmentations=False,drop_last=True)
        predictions = []
        inputs = []
        for im, _ in data_loader:
            inputs.append(im.cpu().numpy())
            im = im.to(non_blocking=True, device=device)
            with torch.no_grad():
                output = model(im)#.encoder_q(im_1,im_2)
                output = output.cpu().numpy()
                predictions.append(output)
        predictions = np.concatenate(predictions,axis=0)
        inputs = np.concatenate(inputs,axis=0)
        mse = np.power(predictions-inputs,2)
        th = np.mean(mse,axis=(0,1,3,4))+np.std(mse,axis=(0,1,3,4))
        # th_v = np.mean(mse[:,:,0,:,:],axis=(0,2,3))+np.std(mse[:,:,0,:,:],axis=(0,2,3))
        # th_h = np.mean(mse[:,:,1,:,:],axis=(0,2,3))+np.std(mse[:,:,1,:,:],axis=(0,2,3))
        logger.info('Threshold for normal data: {}'.format(th))
        #save on json file
        threshold_path = os.path.join(result_path, "threshold.json")
        thresh_dict = {"threshold":th[:2].tolist()}
        with open(threshold_path, "w") as f:
            json.dump(thresh_dict, f)
        proj.log_artifact(name="threshold", kind="artifact", source=threshold_path)
        del predictions
    else:
        logger.info("Recupero soglie per anomaly detection")
        threshold_artifact = proj.get_artifact("threshold")
        threshold_path = threshold_artifact.download(data_path,overwrite=True)
        with open(threshold_path, "r") as f:
            thresh_dict = json.load(f)
        th = thresh_dict["threshold"]
        # th_v = np.array(thresh_dict["threshold_verticale"],dtype=np.float32)
        # th_h = np.array(thresh_dict["threshold_verticale"],dtype=np.float32)

    logger.info("Processing image time series")
    buffer = patch_size//3
    mini_patch_size = patch_size-(buffer*2)
    to_add_first_rows = mini_patch_size-(input_image.shape[2]%mini_patch_size)
    to_add_first_cols = mini_patch_size-(input_image.shape[3]%mini_patch_size)
    imageTS_padded = np.pad(input_image, ((0,0), (0,0), (0, to_add_first_rows), (0, to_add_first_cols)), 'symmetric')
    n_step_h = imageTS_padded.shape[2]//mini_patch_size
    n_step_w = imageTS_padded.shape[3]//mini_patch_size
    imageTS_padded = np.pad(imageTS_padded, ((0,0), (0,0), (buffer,buffer), (buffer,buffer)), 'symmetric')
    imageTS_reshaped = dataset_from_image(imageTS_padded,patch_size=patch_size, n_step_h=n_step_h, n_step_w=n_step_w,step=mini_patch_size)
    for i in range(len(imageTS_reshaped)):
        np.save(os.path.join(inference_dataset_folder,f"{i:06d}.npy"),imageTS_reshaped[i])
    del imageTS_padded,imageTS_reshaped
    gc.collect()
    #imageTS_reshaped[np.isnan(imageTS_reshaped)] = 0
    # imageTS_reshaped = torch.from_numpy(imageTS_reshaped)#.to(device)
    # test_dataset = torch.utils.data.TensorDataset(imageTS_reshaped) # (N,C,T,H,W)
    # test_dataset = InferenceDataset(imageTS_reshaped)

    # test_loader = torch.utils.data.DataLoader(
    #     test_dataset, batch_size=batch_size, shuffle=False # adjust batch_size to fit GPU
    # )
    test_loader = InSARDataLoader(inference_dataset_folder,batch_size=batch_size,shuffle=False,
                                  num_workers=1, augmentations=False)
    preds = []
    with torch.no_grad():
        for im,_ in test_loader:
            im = im.to(device)  # unpack tuple
            out= model(im)
            preds.append(out.cpu().numpy().astype(np.float16))

        preds = np.concatenate(preds,axis=0)
    gc.collect()
    results_unpadded = preds[:,:,:,buffer:(buffer+mini_patch_size),buffer:(buffer+mini_patch_size)]
    del preds
    output_image = reconstruct_from_patches(results_unpadded, 
                                            full_size=(imageTS.shape[2]+to_add_first_rows,imageTS.shape[3]+to_add_first_rows), 
                                            patch_size=mini_patch_size)
    del results_unpadded
    output_image = output_image[:,:,:imageTS.shape[2],:imageTS.shape[3]]
    gc.collect()

    # imageTS = np.zeros([len(list_feature_path),2,rows,cols],np.float32)
    # for i, path in enumerate(list_feature_path):
    #     f_path = os.path.join(feature_path,path)
    #     vertical_displ_sum_ds = gdal.Open(os.path.join(f_path,"somma_cumulata_scostamento_verticale_AOI.tif"), gdal.GA_ReadOnly)
    #     imageTS[i,0,:,:] = resize_array(vertical_displ_sum_ds.GetRasterBand(1).ReadAsArray(),(rows,cols))
    #     vertical_displ_sum_ds = None

    #     horizontal_displ_sum_ds = gdal.Open(os.path.join(f_path,"somma_cumulata_scostamento_orizzontale_AOI.tif"), gdal.GA_ReadOnly)
    #     imageTS[i,1,:,:] = resize_array(horizontal_displ_sum_ds.GetRasterBand(1).ReadAsArray(),(rows,cols))
    #     horizontal_displ_sum_ds = None


    logger.info("Anomaly detection")
    mse_map = np.power(output_image-input_image,2)
    anomaly_map = np.logical_and(np.any(mse_map[:,0,:,:]>th[0],axis=0),
                                 np.any(mse_map[:,1,:,:]>th[1],axis=0))
    # th = 0.006
    # anomaly_vertical = np.logical_or(np.any(imageTS[:,0,:,:]>th,axis=0),np.any(imageTS[:,0,:,:]<-th,axis=0))
    # anomaly_horizontal = np.logical_or(np.any(imageTS[:,1,:,:]>th,axis=0),np.any(imageTS[:,1,:,:]<-th,axis=0))
    # anomaly_map = np.logical_and(anomaly_vertical,anomaly_horizontal)
    print(f"Number of anomaly pixels: {np.sum(anomaly_map)}")
    # control_mask_v = np.logical_and(np.all(imageTS[:,0,:,:]<0.6,axis=0),np.all(imageTS[:,0,:,:]>-0.6,axis=0))
    # control_mask_h = np.logical_and(np.all(imageTS[:,1,:,:]<0.6,axis=0),np.all(imageTS[:,1,:,:]>-0.6,axis=0))
    # control_mask = np.logical_or(control_mask_v,control_mask_h)
    # anomaly_map = np.logical_and(anomaly_map,control_mask)
    # print(f"Number of anomaly pixels after removing pixel values > 0.06: {np.sum(anomaly_map)}")

    n_nan_mask_vertical = np.sum(np.isnan(imageTS[:,0,:,:]),axis=0)<=3
    print(f"Number of True pixel in n_nan_mask vertical: {np.sum(n_nan_mask_vertical)}")
    n_nan_mask_horizontal = np.sum(np.isnan(imageTS[:,1,:,:]),axis=0)<=3
    print(f"Number of True pixel in n_nan_mask horizontal: {np.sum(n_nan_mask_horizontal)}")
    n_nan_mask = np.logical_and(n_nan_mask_vertical,n_nan_mask_horizontal)
    print(f"Number of True pixel in n_nan_mask: {np.sum(n_nan_mask)}")
    anomaly_map = np.logical_and(anomaly_map,n_nan_mask)
    print(f"Number of anomaly pixels after removing pixels with more than 3 nan values in time: {np.sum(anomaly_map)}")

    logger.info("Creazione vettoriali")
    polygon_path, centroid_path = mask_to_vectors(anomaly_map.astype(np.uint8),
                                                  geo_transform=gt,
                                                  projection=projection,
                                                  polygon_path=os.path.join(result_path,f"anomaly_map_poly_{start_date}_{end_date}.geojson"),
                                                  centroid_path=os.path.join(result_path,f"anomaly_map_centroid_{start_date}_{end_date}.geojson"),
                                                  connectedness=8,
                                                  min_area=1800,
                                                  point_on_surface=True
                                                  )
    if polygon_path is None:
        logger.warning("Exiting from the process since no anomaly area has been detected")
        return
    else:
        field_names = [dates[-8:] for dates in list_feature_path]
        # centroid_path_ver = add_polygon_time_series_means(
        #     polygon_path=polygon_path,
        #     centroid_path=centroid_path,
        #     series=imageTS[:,0,:,:],
        #     geo_transform=gt,
        #     projection=projection,
        #     output_path=os.path.join(result_path,f"anomaly_map_centroid_{start_date}_{end_date}_vertical.geojson"),
        #     field_names=field_names,
        #     all_touched=False
        # )
        # centroid_path_ew = add_polygon_time_series_means(
        #         polygon_path=polygon_path,
        #         centroid_path=centroid_path,
        #         series=imageTS[:,1,:,:],
        #         geo_transform=gt,
        #         projection=projection,
        #         output_path=os.path.join(result_path,f"anomaly_map_centroid_{start_date}_{end_date}_ew.geojson"),
        #         field_names=field_names,
        #         all_touched=False
        #     )
        output_path = build_displacement_points(
            polygon_path=polygon_path,
            centroid_path=centroid_path,
            vertical_series=imageTS[:,0,:,:],
            ew_series=imageTS[:,1,:,:],
            dates=field_names,
            geo_transform=gt,
            projection=projection,
            output_path=os.path.join(result_path,f"anomaly_map_{start_date}_{end_date}.geojson"),
            vertical_unit="mm",vertical_scale=1000,
            ew_unit="mm",ew_scale=1000,
            all_touched=False,
            include_crs=True
        )
        logger.info("Salvataggio artefatto")
        upload_artifact(artifact_name="05_outputs", project_name=proj_name, src_path=output_path)

if __name__ == "__main__":
    _configure_logging()
    logger.info("Lettura parametri di input")
    if len(sys.argv) < 2:
        logger.error("Uso: python job_anomaly_detection.py '<json_input>'")
        sys.exit(1)
    try:
        parsed_input = _load_json_argument(sys.argv[1])
        main(parsed_input)
    except Exception:
        logger.exception("Il job è terminato con un errore non gestito.")
        sys.exit(1)
    