"""Interface for the Sensaphone Sentinel REST API.

``__version__`` is reported in every handler result body (``library_version``) and
on login, so the version of the Lambda layer that is actually running can be read
back from CloudWatch. Keep it in step with ``pyproject.toml``;
``tests/test_version.py`` fails if the two drift.
"""

__version__ = "0.8.0"
