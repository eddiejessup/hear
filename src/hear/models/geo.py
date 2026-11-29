from hear.models.common import HearModel


class GeoContext(HearModel):
    lat: float
    lon: float
    short_label: str
    full_address: str
    road: str
    neighborhood: str
    city: str


class PlaceSearchResult(HearModel):
    lat: float
    lon: float
    label: str
    detail: str
