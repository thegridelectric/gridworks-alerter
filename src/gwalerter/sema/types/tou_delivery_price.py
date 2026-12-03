from typing import Literal
from gwalerter.sema.base import SemaType
from gwalerter.sema.enums import TouPeriod
from gwalerter.sema.property_format import PositiveFloat


class TouDeliveryPrice(SemaType):
    """Sema: https://schemas.electricity.works/types/tou.delivery.price/000"""

    season: str
    period: TouPeriod
    usd_per_mwh: PositiveFloat
    type_name: Literal["tou.delivery.price"] = "tou.delivery.price"
    version: Literal["000"] = "000"
