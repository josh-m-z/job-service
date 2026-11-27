from pydantic import BaseModel, Field, model_validator

from backend.handlers import HANDLERS


class JobCreate(BaseModel):
    job_type: str = Field(min_length=1)
    payload: dict
    idempotency_key: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_payload(self):
        handler = HANDLERS.get(self.job_type)
        if handler is None:
            raise ValueError("Unsupported job type")
        self.payload = handler.validate(self.payload)
        return self
