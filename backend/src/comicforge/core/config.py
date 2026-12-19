import os
from typing import Literal

from pydantic import BaseModel


class Settings(BaseModel):
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @classmethod
    def from_environment(cls) -> "Settings":
        log_level = os.environ.get("COMICFORGE_LOG_LEVEL", "INFO").upper()
        return cls.model_validate({"log_level": log_level})
