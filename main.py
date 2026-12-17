import traceback
from fastapi import FastAPI

app = FastAPI()
IMPORT_ERRORS = {}

for mod_name, stmt in [
    ("dotenv", "from dotenv import load_dotenv"),
    ("httpx", "import httpx"),
    ("passlib_bcrypt", "from passlib.context import CryptContext; pwd_context = CryptContext(schemes=['bcrypt'], deprecated='auto')"),
    ("schemas", "import schemas"),
]:
    try:
        exec(stmt, {})
    except Exception:
        IMPORT_ERRORS[mod_name] = traceback.format_exc()


@app.get("/")
def root():
    return {
        "status": "ok" if not IMPORT_ERRORS else "import_error",
        "errors": IMPORT_ERRORS,
    }
