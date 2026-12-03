"""MedLinkAI test environment entry point."""

from benchmark_e2e_steady import Target, main


TARGET = Target(label="test", base="http://10.16.3.16:3160", dataset_id="fb850778372011f195bd2a5fbb884e34", windows_per_level=3)


if __name__ == "__main__":
    raise SystemExit(main(TARGET))
