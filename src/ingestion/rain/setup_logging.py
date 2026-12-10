import logging
import os
import sys

DEFAULT_LOG_PREFIX = "[RSLM-RAIN]"


class _PrefixFilter(logging.Filter):
    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    def filter(self, record):
        if not getattr(record, "_prefixed", False):
            # Only escape % when logging will %-format the message
            prefix = self.prefix.replace("%", "%%") if record.args else self.prefix
            record.msg = f"{prefix} {record.msg}"
            record._prefixed = True
        return True


def setup_logging(prefix=None):
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(handler)

    logger = logging.getLogger(__name__)

    if prefix is None:
        prefix = os.environ.get("LOG_PREFIX", DEFAULT_LOG_PREFIX)

    # setup_logging() is called from many modules, so don't stack filters
    for f in [f for f in logger.filters if isinstance(f, _PrefixFilter)]:
        logger.removeFilter(f)
    if prefix:
        logger.addFilter(_PrefixFilter(prefix))

    return logger
