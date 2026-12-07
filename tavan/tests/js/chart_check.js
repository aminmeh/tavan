// Renders chart.js inside an RTL page and prints where the first and the last bar are drawn
// and the date labels. Usage: node chart_check.js <path/to/chart.js> [screenshot.png]
const { chromium } = require("playwright");
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 900, height: 520 } });
  await page.setContent(`<html dir="rtl" lang="fa"><body style="background:#0d1117">
    <div class="chart-box" dir="ltr" style="direction:ltr"><canvas id="c" dir="ltr" style="width:860px;height:440px;display:block"></canvas></div>
  </body></html>`);
  await page.addScriptTag({ path: process.argv[2] });
  const out = await page.evaluate(() => {
    const hist = [];
    for (let i = 0; i < 120; i++) {                       // a strong uptrend, oldest first
      const c = 1000 + i * 10;
      hist.push({ date: 20260601 + i, date_jalali: "D" + String(i).padStart(3, "0"),
                  open: c - 4, high: c + 6, low: c - 8, close: c, rsi: 60, macd_hist: 1 });
    }
    const chart = new SimpleChart(document.getElementById("c"));
    chart.setData(hist, {});
    return { first: chart._x(0, hist.length), last: chart._x(hist.length - 1, hist.length),
             labels: chart.xLabels, lastDate: hist[hist.length - 1].date_jalali };
  });
  if (process.argv[3]) await page.screenshot({ path: process.argv[3] });
  console.log(JSON.stringify(out));
  await browser.close();
})();
