from fastapi import FastAPI

from backend.routes.jobs import router
from backend.routes.crawls import router as crawls_router

app = FastAPI(title="Website Auditing Job Infrastructure")
app.include_router(router)

app.include_router(crawls_router)
