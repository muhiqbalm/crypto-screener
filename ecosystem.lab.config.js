// PM2 config for the Strategy Lab worker (bmtm-lab-worker), run by user bmtm.
//   pm2 start ecosystem.lab.config.js && pm2 save        (all three apps: ecosystem.config.js)
// Paths come from BMTM_HOME (default /srv/bmtm), see docs/ops/migrasi-user-bmtm.md.
// The worker runs under the screener venv; each job runs in a child process
// using the bmtm-v2 venv interpreter (LAB_ENGINE_PYTHON), niced and memory-capped.
const path = require("path");

const HOME = (process.env.BMTM_HOME || "/srv/bmtm").replace(/\/+$/, "");
const APP = path.join(HOME, "crypto-screener");
const PM2_LOGS = path.join(HOME, ".pm2/logs");

module.exports = {
  apps: [
    {
      name: "bmtm-lab-worker",
      cwd: APP,
      script: "main_lab_worker.py",
      interpreter: path.join(APP, ".venv/bin/python"),
      autorestart: true,
      max_restarts: 20,
      restart_delay: 5000,
      kill_timeout: 15000,
      max_memory_restart: "300M",
      env: {
        PYTHONUNBUFFERED: "1",
        BMTM_HOME: HOME,
        PM2_HOME: path.join(HOME, ".pm2"),
        PATH: [path.join(HOME, ".local/bin"), "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"].join(":"),
        LAB_DB_PATH: path.join(APP, "data/lab/lab.db"),
        LAB_ENGINE_PATH: path.join(HOME, "bmtm-lab-engine"),
        LAB_ENGINE_PYTHON: path.join(HOME, "bmtm-v2/venv/bin/python"),
        LAB_DATA_DIR: path.join(APP, "data/lab/cache/perp"),
        LAB_ARTIFACTS_DIR: path.join(APP, "data/lab/artifacts"),
        // live check + weekly report sources (explicit, so older code finds them too)
        LAB_LIVECHECK_APP_GLOBS: [
          path.join(PM2_LOGS, "bmtm-api-out*.log*"),
          path.join(PM2_LOGS, "bmtm-api-error*.log*"),
          path.join(HOME, "bmtm_webhook_evidence*.log"),
        ].join(","),
        LAB_DEPLOY_LOG_PATH: path.join(HOME, "logs/bmtm-deploy.log"),
        LAB_BACKUP_LOG_PATH: path.join(HOME, "logs/bmtm-backup.log"),
        LAB_MAX_CONCURRENT_JOBS: "1",
        LAB_JOB_NICE: "15",
        LAB_JOB_MEM_MB: "6144",
        LAB_JOB_TIMEOUT_S: "10800",
        // per job type (run mode or job kind); unlisted types use LAB_JOB_TIMEOUT_S
        LAB_JOB_TIMEOUTS: "backtest=3600,validate=10800,optimize=18000",
        // scan cells running at once (never more than LAB_MAX_CONCURRENT_JOBS) and the
        // 1-min load/CPU above which no EXTRA heavy job starts (prod shares this VPS)
        LAB_SCAN_MAX_CONCURRENT: "1",
        LAB_MAX_LOAD_PER_CPU: "0.75",
        LAB_OPTUNA_MAX_TRIALS: "60",
      },
    },
  ],
};
