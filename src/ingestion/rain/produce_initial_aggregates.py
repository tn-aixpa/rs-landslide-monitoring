import os
import subprocess
from datetime import date
from pathlib import Path

import digitalhub as dh
from clip_all import clip_rasters
from context import RunContext
from setup_logging import setup_logging


def running_on_digital_hub():
    return os.environ.get("DHCORE_ENDPOINT") is not None


logger = setup_logging(prefix="[RS-RAIN]" if running_on_digital_hub() else None)


def add_months(sourcedate, months):
    month = sourcedate.month - 1 + months
    year = sourcedate.year + month // 12
    month = month % 12 + 1
    day = min(
        sourcedate.day,
        [
            31,
            29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
            31,
            30,
            31,
            30,
            31,
            31,
            30,
            31,
            30,
            31,
        ][month - 1],
    )
    return date(year, month, day)


def main(
    data_location: str,
    output_dir: str,
    start_str,
    end_str,
    project_name: str | None = None,
    input_artifact_name: str | None = None,
    output_artifact_name: str | None = None,
):
    """

    Args:
        data_location (str): Where input data are. Or where input datasets are downloaded to from artifact on platform.
        output_dir (str): _description_
        start_str (str, optional): _description_. Defaults to "2020-01-01".
        end_str (str, optional): _description_. Defaults to "2021-12-23".
        project_name (str | None, optional): _description_. Defaults to None.

    Raises:
        ValueError: _description_
    """
    if running_on_digital_hub():
        # If on digital hub, download artifact
        if not project_name:
            raise ValueError(
                "project_name must be specified while running on digital hub"
            )

        if not input_artifact_name:
            raise ValueError(
                "input_artifact_name must be specified while running on digital hub"
            )

        if not output_artifact_name:
            raise ValueError(
                "output_artifact_name must be specified while running on digital hub"
            )

        project = dh.get_project(project_name)
        artifact = project.get_artifact(input_artifact_name)
        DATA_DIR = Path(data_location)
        DATA_DIR.mkdir(
            exist_ok=True
        )  # folder likely won't exist locally in function runner, so create
        logger.info("Downloading artifact")
        artifact.download(
            str(DATA_DIR), overwrite=True
        )  # don't know if accepts Path instance

        DATA_DIR = DATA_DIR / Path(data_location).name  # platform weirdness
        logger.info(f"DATA_DIR is now {DATA_DIR}")
        if DATA_DIR.exists():
            logger.info("Artifact download successful")
        else:
            raise FileNotFoundError("Artifact download failed")

    else:
        DATA_DIR = Path(data_location)
        if not DATA_DIR.exists():
            raise ValueError(f"{DATA_DIR} does not exist")
    boundary_path = RunContext(DATA_DIR).clip_boundary_path
    if not boundary_path.exists():
        raise FileNotFoundError(f"Clip boundary {boundary_path} does not exist")

    output_dir = Path(output_dir)
    unclipped_dir = output_dir / "unclipped"
    unclipped_dir.mkdir(parents=True, exist_ok=True)

    START_DATE = date.fromisoformat(start_str)
    END_LIMIT = date.fromisoformat(end_str)
    current_start = START_DATE

    unclipped_tifs = []

    while current_start < END_LIMIT:
        current_end = min(add_months(current_start, 4), END_LIMIT)

        date_from_str = current_start.strftime("%d/%m/%Y")
        date_to_str = current_end.strftime("%d/%m/%Y")

        tag = f"{current_start.strftime('%d_%m_%Y')}_to_{current_end.strftime('%d_%m_%Y')}"
        csv_path = f"/tmp/rain_{tag}.csv"
        tif_path = unclipped_dir / f"rain_{tag}.tif"
        unclipped_tifs.append(tif_path)
        print(f"\n Processing: {date_from_str} -> {date_to_str}")
        src_dir = Path(__file__).parent

        logger.info("Downloading daily observations")
        subprocess.run(
            [
                "python",
                src_dir / "daily_observations_download.py",
                f"--data-dir={DATA_DIR}",
                f"--date-from={date_from_str}",
                f"--date-to={date_to_str}",
                f"--output-file={csv_path}",
            ],
            check=True,
        )

        logger.info("Interpolating output")
        subprocess.run(
            [
                "python",
                src_dir / "daily_rain_interpolation.py",
                f"--data-dir={DATA_DIR}",
                f"--observations-file={csv_path}",
                f"--aggregate-output-file={tif_path}",
            ],
            check=True,
        )

        current_start = current_end
        logger.info(f"Completed {current_start} successfully")

    logger.info(f"Clipping outputs to {boundary_path}")
    clipped_tifs = clip_rasters(unclipped_tifs, boundary_path, output_dir)
    # unfortunately platform doesn't accept Path instances everywhere.
    artifact_sources = [str(p) for p in clipped_tifs]

    if running_on_digital_hub():
        src = (
            artifact_sources[0] if len(artifact_sources) == 1 else artifact_sources
        )  # Workaround for dh bug in v0.14
        dh.log_artifact(project=project_name, name=output_artifact_name, source=src)
