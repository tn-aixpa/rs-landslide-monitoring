import argparse
import subprocess
from datetime import date
from pathlib import Path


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


DATA_DIR = "/home/jfleming/Documents/rs-landslide-monitoring/data2"
SRC_DIR = Path("/home/jfleming/Documents/rs-landslide-monitoring/src/ingestion/rain")
OUTPUT_DIR = Path(
    "/home/jfleming/Documents/rs-landslide-monitoring/data2/output/interpolated_daily_output"
)

def main(data_dir: str, output_dir:str, start_str="2020_01_01", end_str="2021_12_23"):
    START_DATE = date.fromisoformat(start_str)
    END_LIMIT = date.fromisoformat(end_str)
    current_start = START_DATE
    while current_start < END_LIMIT:
        current_end = min(add_months(current_start, 4), END_LIMIT)

        date_from_str = current_start.strftime("%d/%m/%Y")
        date_to_str = current_end.strftime("%d/%m/%Y")

        tag = f"{current_start.strftime('%d_%m_%Y')}_to_{current_end.strftime('%d_%m_%Y')}"
        csv_path = f"/tmp/rain_{tag}.csv"
        tif_path = OUTPUT_DIR / f"rain_{tag}.tif"

        print(f"\n Processing: {date_from_str} -> {date_to_str}")

        # 1. Download daily observations
        subprocess.run(
            [
                "python",
                SRC_DIR / "daily_observations_download.py",
                f"--data-dir={DATA_DIR}",
                f"--date-from={date_from_str}",
                f"--date-to={date_to_str}",
                f"--output-file={csv_path}",
            ],
            check=True,
        )

        # 2. Rain interpolation (Assumes --output-file for the output geotiff flag)
        subprocess.run(
            [
                "python",
                SRC_DIR / "daily_rain_interpolation.py",
                f"--data-dir={DATA_DIR}",
                f"--observations-file={csv_path}",
                f"--aggregate-output-file={tif_path}",
            ],
            check=True,
        )

        current_start = current_end


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument("")

    main()
