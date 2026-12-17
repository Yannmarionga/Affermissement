import traceback
from fastapi import FastAPI

app = FastAPI()

STARTUP_ERROR = None

try:
    import database
    import models
    models.Base.metadata.create_all(bind=database.engine)
except Exception:
    STARTUP_ERROR = traceback.format_exc()


@app.get("/")
def root():
    if STARTUP_ERROR:
        return {"status": "error", "stage": "db_or_models_init", "detail": STARTUP_ERROR}
    return {"status": "ok", "db_url_scheme": database.DATABASE_URL.split("://")[0]}
