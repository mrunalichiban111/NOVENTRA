from fastapi import FastAPI

from app.api.businesses import router as businesses_router
from app.api.contact import router as contact_router
from app.api.improve import router as improve_router
from app.api.names import router as names_router
from app.api.personas import router as personas_router
from app.api.site_export import router as site_export_router
from app.api.sites import internal as internal_sites_router
from app.api.sites import router as sites_router
from app.api.waitlist import router as waitlist_router
from app.api.waitlist_stats import router as waitlist_stats_router

app = FastAPI(title="NOVENTRA API")
app.include_router(businesses_router)
app.include_router(names_router)
app.include_router(sites_router)
app.include_router(site_export_router)
app.include_router(internal_sites_router)  # outside /api on purpose (docs/deploy.md)
app.include_router(contact_router)
app.include_router(waitlist_router)
app.include_router(waitlist_stats_router)
app.include_router(personas_router)
app.include_router(improve_router)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
