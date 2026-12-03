// All three BMTM apps for PM2 of user bmtm (BMTM_HOME, default /srv/bmtm):
//   pm2 start ecosystem.config.js && pm2 save
//   pm2 start ecosystem.config.js --only bmtm-api            (one app)
module.exports = {
  apps: [
    ...require("./ecosystem.api.config.js").apps,
    ...require("./ecosystem.lab.config.js").apps,
    ...require("./ecosystem.web.config.js").apps,
  ],
};
