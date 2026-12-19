"""Server entry point: app from env, enrol list seeded from enrol_seed.csv (made up patients) once."""
import csv
from pathlib import Path

from .app import Settings, create_app
from .kipps import HttpKipps
from .rehydrate import rehydrate
from .store import Store

SEED = Path(__file__).resolve().parent / "enrol_seed.csv"


def seed(store: Store, path: Path = SEED) -> int:
    added = 0
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            code = row["code"].strip().upper()
            if store._run("select 1 from enrol where code=?", (code,)).fetchone():
                continue  # keep a code that is already bound to a phone
            store.add_enrol(code, row["name"], "", row["eye"], row["surgery_date"], row["language"], age=row["age"])
            added += 1
    return added


settings = Settings.from_env()
store = Store(settings.db_path)
seed(store)
kipps = HttpKipps(settings.kipps_api_key) if settings.kipps_api_key else None
if kipps:
    rehydrate(store, kipps, roster=settings.nurse_roster)
app = create_app(settings, store, kipps)


@app.get("/health")
def health():
    return {"ok": True}
