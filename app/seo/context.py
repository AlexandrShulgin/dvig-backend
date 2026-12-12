from dataclasses import dataclass

from geo.models import City
from catalog.models import Brand, Product, Category, PartType
from vehicle.models import Body, Mark, Model, Engine, Generation, Modification, Complectation


@dataclass(frozen=True, slots=True)
class SEOContext:
    city: City | None = None
    category: Category | None = None
    part_type: PartType | None = None
    brand: Brand | None = None
    mark: Mark | None = None
    model: Model | None = None
    generation: Generation | None = None
    body: Body | None = None
    engine: Engine | None = None
    modification: Modification | None = None
    complectation: Complectation | None = None
    product: Product | None = None
    canonical_url: str | None = None
    query: str | None = None

    def combination(self) -> frozenset[str]:
        fields = (
            'category',
            'part_type',
            'brand',
            'mark',
            'model',
            'generation',
            'body',
            'engine',
            'modification',
            'complectation',
            'product',
        )
        return frozenset(name for name in fields if getattr(self, name) is not None)
