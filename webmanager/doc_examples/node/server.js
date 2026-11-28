// A tiny app with no dependencies: counts visits in /data.
const http = require("http");
const fs = require("fs");
const path = require("path");

const port = Number(process.env.PORT || 8080);
const dataDir = process.env.DATA_DIR || "/data";
const counterFile = path.join(dataDir, "visits.txt");
const title = process.env.SITE_TITLE || "My app";

function readVisits() {
  try { return Number(fs.readFileSync(counterFile, "utf8")) || 0; } catch { return 0; }
}

http.createServer((req, res) => {
  if (req.url === "/health") {
    res.writeHead(200, { "Content-Type": "text/plain" });
    return res.end("ok");
  }
  const visits = readVisits() + 1;
  fs.writeFileSync(counterFile, String(visits));
  res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
  res.end(`<h1>${title}</h1><p>Visit number ${visits}.</p>`);
}).listen(port, "0.0.0.0", () => console.log(`Listening on ${port}`));
