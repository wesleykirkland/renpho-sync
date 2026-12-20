"""renpho-sync: a Renpho smart scale's daily body composition into Health Assistant
(see README.md)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("renpho-sync")
except PackageNotFoundError:  # pragma: no cover - run from a source tree without installing
    __version__ = "0.0.0"
