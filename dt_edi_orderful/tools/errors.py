# License OPL-1. See the module manifest license key.


class EdiMappingError(Exception):
    """A document could not be mapped. The EDI message is kept; no business document is created."""

    def __init__(self, errors):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = [str(error) for error in errors if error]
        super().__init__('\n'.join(self.errors))
