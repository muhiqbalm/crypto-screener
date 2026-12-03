// PM2 config for bmtm-api (FastAPI + TradingView webhook, port 8000), run by user bmtm.
//   pm2 start ecosystem.api.config.js && pm2 save        (all three apps: ecosystem.config.js)
// Paths come from BMTM_HOME (default /srv/bmtm), see docs/ops/migrasi-user-bmtm.md.
// kill_timeout: on stop/restart the API gets 30 s to finish in-flight webhook work before
// PM2 sends SIGKILL. No max_memory_restart here: a restart would cut the live webhook.
const path = require("path");

const HOME = (process.env.BMTM_HOME || "/srv/bmtm").replace(/\/+$/, "");
const APP = path.join(HOME, "crypto-screener");

module.exports = {
  apps: [
    {
      name: "bmtm-api",
      cwd: APP,
      script: "main_api.py",
      interpreter: path.join(APP, ".venv/bin/python"),
      autorestart: true,
      kill_timeout: 30000,
      env: {
        PYTHONUNBUFFERED: "1",
        BMTM_HOME: HOME,
        PM2_HOME: path.join(HOME, ".pm2"),
        PATH: [path.join(HOME, ".local/bin"), "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"].join(":"),
        // deploy/backup history in the weekly report (explicit, so older code finds them too)
        LAB_DEPLOY_LOG_PATH: path.join(HOME, "logs/bmtm-deploy.log"),
        LAB_BACKUP_LOG_PATH: path.join(HOME, "logs/bmtm-backup.log"),
      },
    },
  ],
};
