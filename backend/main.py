from fastapi import FastAPI

from backend.routes.jobs import router

app = FastAPI(title="Website Auditing Job Infrastructure")
app.include_router(router)
