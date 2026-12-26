"""Siftar: offline tagging, sorting and archiving for Immich."""

import os

# ONNX Runtime's official builds report their use to Microsoft unless this is set
# before the library loads (its Privacy.md). Set here, so that it holds for every
# part of Siftar and every process it starts, in and outside the images.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

__version__ = "0.1.0-beta.12"
