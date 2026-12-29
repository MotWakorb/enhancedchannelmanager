"""Errors raised by ``DispatcharrClient.upload_logo_file``.

Kept out of ``dispatcharr_client`` so the client's contract sweep, which
refuses classes there with bases from other modules, stays exact. Free of app
imports.
"""


class LogoFileExistsError(Exception):
    """Dispatcharr 0.30+ refused a logo upload because the file name is taken.

    ``filename`` is the name ECM sent. Dispatcharr stores uploads at
    ``/data/logos/<filename>``, so the existing logo row, when there is one,
    has that path as its ``url``. The upstream body is not carried.
    """

    def __init__(self, filename: str):
        self.filename = filename
        super().__init__(
            "Logo upload refused: Dispatcharr already holds a logo file with this name"
        )

    @property
    def dispatcharr_path(self) -> str:
        """The ``url`` Dispatcharr gives a logo uploaded under this name."""
        # Upstream keeps ``Path(filename).name`` (POSIX: "/" is the only separator).
        return "/data/logos/" + self.filename.rsplit("/", 1)[-1]
