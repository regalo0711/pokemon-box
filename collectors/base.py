from typing import Protocol

from pokemon_box.models import PriceRecord


class Collector(Protocol):
    def collect(self) -> list[PriceRecord]: ...

