import os


def running_on_digital_hub():
    return os.environ.get("DHCORE_ENDPOINT") is not None
