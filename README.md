# crypto-screener

BMTM backend: FastAPI service with the multi-factor crypto futures screener,
market intel, TradingView webhook trading, and the Strategy Lab API + worker.

## Quick start

```bash
# 1. Install dependencies
pip install -r requirements-dev.txt   # or requirements.txt for production only

# 2. Configure environment
cp .env.example .env
# edit .env

# 3. Run the API server
python main_api.py            # add --reload for development

# 4. Run the tests
pytest
```

## Deployment

Production runs natively under PM2 on the VPS as user `bmtm`, with every path
under `BMTM_HOME` (default `/srv/bmtm`; see `src/config/paths.py`). The three apps
(`bmtm-api`, `bmtm-lab-worker`, `bmtm-web`) are defined in `ecosystem.config.js`
(`ecosystem.api/lab/web.config.js`). Deploys go through `ops/bmtm-deploy.sh`
(installed as `~/bin/bmtm-deploy`, run as `bmtm`). The move from root is described in
[docs/ops/migrasi-user-bmtm.md](docs/ops/migrasi-user-bmtm.md) (`ops/migrate-to-user.sh`).
The older `./deploy.sh` (`git pull`, pip install, restart `bmtm-api`, health check) is
still called by `.github/workflows/deploy.yml`.

A `Dockerfile` / `docker-compose.yml` are also kept for container builds.

## Project layout

| Path | Purpose |
|------|---------|
| `main_api.py` | API entry point (uvicorn, `src.api.app:create_app`). |
| `main_lab_worker.py` | Strategy Lab worker entry point. |
| `src/` | Application source. `src/trading/` is the live webhook trading path. |
| `tests/` | Pytest suite. |
| `docs/` | Design doc, debug API guide, quick test. |
| `tradingview/` | Pine Script source of the live strategy. |
| `output/logs/` | Runtime logs (not tracked). |

## Documentation

- [Design](docs/design.md)
- [Debug API guide](docs/DEBUG_API_GUIDE.md)
- [Quick test](docs/QUICK_TEST.md)
