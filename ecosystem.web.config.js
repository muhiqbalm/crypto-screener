// PM2 config for bmtm-web (Next.js frontend, 127.0.0.1:3000), run by user bmtm.
//   pm2 start ecosystem.web.config.js && pm2 save        (all three apps: ecosystem.config.js)
// Same command as before the move: `npm start -- -p 3000 -H 127.0.0.1` in the frontend folder.
// Paths come from BMTM_HOME (default /srv/bmtm), see docs/ops/migrasi-user-bmtm.md.
const path = require("path");

const HOME = (process.env.BMTM_HOME || "/srv/bmtm").replace(/\/+$/, "");

module.exports = {
  apps: [
    {
      name: "bmtm-web",
      cwd: path.join(HOME, "crypto-screener-fe"),
      script: "npm",
      args: "start -- -p 3000 -H 127.0.0.1",
      autorestart: true,
      env: {
        BMTM_HOME: HOME,
        PATH: [path.join(HOME, ".local/bin"), "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"].join(":"),
      },
    },
  ],
};
