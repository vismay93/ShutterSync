"""ShutterSync local-first photo organizer."""

try:
    from pillow_heif import register_heif_opener

    # ShutterSync renders its own JPEG derivatives and does not need auxiliary
    # thumbnails embedded in HEIF containers.
    register_heif_opener(thumbnails=False)
except ImportError:
    # Kept import-safe for diagnostics; requirements.txt installs the decoder.
    pass

__version__ = "0.9.3"
