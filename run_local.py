"""Run locally, including Windows --target dependencies when present."""
from pathlib import Path
import sys,site,os
ROOT=Path(__file__).resolve().parent
os.chdir(ROOT)
deps=ROOT/".deps"
if deps.exists():
    sys.path.insert(0,str(deps))
    site.addsitedir(str(deps))
from dotenv import load_dotenv
load_dotenv(ROOT/".env")
import uvicorn
uvicorn.run("app.main:app",host=os.getenv("HOST","127.0.0.1"),port=int(os.getenv("PORT","8000")))

