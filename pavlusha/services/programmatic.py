"""Resource settings shared by program runners."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ProgramLimits:
    timeout_seconds: int = 60
    max_calls: int = 20
    output_limit: int = 8000

    def __post_init__(self):
        for key, maximum in (("timeout_seconds", 300), ("max_calls", 100), ("output_limit", 16000)):
            value = getattr(self, key)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{key} must be an integer from 1 to {maximum}")
