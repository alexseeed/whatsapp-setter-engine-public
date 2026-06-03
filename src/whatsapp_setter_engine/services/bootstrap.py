from __future__ import annotations

from sqlmodel import Session, select

from ..models import CaseStudy, ResourceAsset
from .libraries import case_study_catalog, resources_catalog


def seed_catalogs(session: Session) -> dict[str, int]:
    seeded_resources = 0
    seeded_case_studies = 0

    for item in resources_catalog():
        existing = session.exec(select(ResourceAsset).where(ResourceAsset.key == item["key"])).first()
        if existing:
            existing.kind = item["kind"]
            existing.title = item["title"]
            existing.url = item["url"]
            existing.summary = item["summary"]
            existing.tags = item.get("tags", [])
        else:
            session.add(ResourceAsset(**item))
        seeded_resources += 1

    for item in case_study_catalog():
        existing = session.exec(select(CaseStudy).where(CaseStudy.key == item["key"])).first()
        if existing:
            existing.title = item["title"]
            existing.summary = item["summary"]
            existing.url = item.get("url")
            existing.niche = item.get("niche")
            existing.service_line = item.get("service_line")
            existing.metrics = item.get("metrics", {})
        else:
            session.add(CaseStudy(**item))
        seeded_case_studies += 1

    return {"resources": seeded_resources, "case_studies": seeded_case_studies}
