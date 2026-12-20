"""Read text in pictures (OCR) with a local ONNX text detector and recogniser.

The text that is read is library content. It is held in memory only, goes
straight into a Siftar block of the asset's Immich description (see
``siftar.describe``), and is never stored, logged, reported or shown.
"""
