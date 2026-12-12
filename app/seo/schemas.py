from ninja import Schema


class SocialMetaSchema(Schema):
    title: str
    description: str
    url: str | None = None
    locale: str | None = None
    image: str
    type: str
    site_name: str
    card: str | None = None


class SEOMetaSchema(Schema):
    title: str
    description: str
    keywords: list[str]
    robots: str
    canonical_url: str | None = None
    h1: str
    og: SocialMetaSchema
    twitter: SocialMetaSchema
    json_ld: list[dict]
