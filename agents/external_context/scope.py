"""Validate configured entity mappings before calling providers."""

import json

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WeatherLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    location_id: str = Field(min_length=1, max_length=100)


class TrendMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keyword: str = Field(min_length=1, max_length=100)
    sku: str = Field(min_length=1, max_length=100)
    location_id: str = Field(min_length=1, max_length=100)


class TrendsScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    geography: str = Field(pattern=r"^[A-Z]{2}(?:-[A-Z0-9]{1,3})?$")
    mappings: list[TrendMapping] = Field(min_length=1, max_length=20)


class CollectionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weather: list[WeatherLocation] = Field(default_factory=list, max_length=20)
    trends: TrendsScope | None = None
    shipments: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def nonempty(self) -> "CollectionScope":
        if not (self.weather or self.trends or self.shipments):
            raise ValueError("At least one provider scope must be configured")
        return self


def parse_scope(raw: str) -> dict:
    return CollectionScope.model_validate(json.loads(raw)).model_dump(exclude_none=True)
