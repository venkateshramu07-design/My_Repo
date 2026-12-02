const { chromium } = require('playwright');
(async () => { const b = await chromium.launch(); const errs = []; const p = await b.newPage({viewport: {width: 1100, height: 800}});
  p.on("pageerror", e => errs.push(String(e)));
  await p.goto("http://localhost:8765/dashboard/test-secret-1234567890"); await p.waitForTimeout(1200);
  await p.click("#reportBtn"); await p.fill("#repFrom", "2026-11-26"); await p.dispatchEvent("#repFrom", "change");
  await p.fill("#repTo", "2026-11-30"); await p.dispatchEvent("#repTo", "change"); await p.waitForTimeout(1200);
  console.log((await p.inputValue("#repText")).split("\n").slice(0, 8).join("\n")); console.log("errors", JSON.stringify(errs)); await b.close(); })();
