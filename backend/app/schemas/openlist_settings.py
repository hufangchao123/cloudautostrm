from __future__ import annotations

from pydantic import BaseModel, Field


class OpenListConfigOut(BaseModel):
    url: str | None = None
    has_token: bool = False
    fallback_mappings: dict[str, str] = Field(default_factory=dict)


class OpenListConfigUpdateIn(BaseModel):
    url: str | None = Field(default=None)
    token: str | None = Field(default=None)
    fallback_mappings: dict[str, str] | None = Field(default=None)


class OpenListEscapeHatchTestIn(BaseModel):
    url: str | None = Field(default=None)
    token: str | None = Field(default=None)
    fallback_mappings: dict[str, str] | None = Field(default=None)


class OpenListMappingTestResultOut(BaseModel):
    key: str
    mount_path: str
    ok: bool
    entry_count: int = 0
    message: str = ""


class OpenListEscapeHatchTestOut(BaseModel):
    ok: bool
    root_ok: bool
    message: str
    mappings: list[OpenListMappingTestResultOut] = Field(default_factory=list)
