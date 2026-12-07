/* Minimal dependency-free canvas chart: candlesticks + SMA/Bollinger + RSI + MACD. */
(function (global) {
  "use strict";

  function niceBounds(min, max) {
    if (min === max) { min -= 1; max += 1; }
    const pad = (max - min) * 0.06;
    return [min - pad, max + pad];
  }

  class SimpleChart {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.history = [];
      this.opts = {};
      this._resize();
      window.addEventListener("resize", () => this.draw());
    }

    _resize() {
      const ratio = window.devicePixelRatio || 1;
      const cssWidth = this.canvas.clientWidth || 800;
      const cssHeight = this.canvas.clientHeight || 420;
      this.canvas.width = cssWidth * ratio;
      this.canvas.height = cssHeight * ratio;
      this.ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      this.w = cssWidth;
      this.h = cssHeight;
    }

    setData(history, opts) {
      this.history = history || [];
      this.opts = opts || {};
      this._resize();
      this.draw();
    }

    draw() {
      const ctx = this.ctx;
      ctx.clearRect(0, 0, this.w, this.h);
      if (!this.history.length) {
        ctx.fillStyle = "#8b9bb0";
        ctx.font = "14px Tahoma";
        ctx.fillText("داده‌ای برای نمایش نیست", 20, 40);
        return;
      }

      const padTop = 8;
      const priceH = this.h * 0.60;
      const rsiH = this.h * 0.17;
      const macdH = this.h * 0.17 - 18;   // 18 px kept for the date axis
      const gap = 6;
      const priceTop = padTop;
      const rsiTop = priceTop + priceH + gap;
      const macdTop = rsiTop + rsiH + gap;

      this._drawPrice(priceTop, priceH);
      this._drawRsi(rsiTop, rsiH);
      this._drawMacd(macdTop, macdH);
      this._drawDates(macdTop + macdH + 2);
    }

    // One x mapping for every panel and the date axis: oldest left, newest right.
    _x(i, n) {
      const step = this.w / n;
      return (i + 0.5) * step;
    }

    // Date labels under the chart (Jalali), about 6 evenly spaced, always incl. the last bar.
    _drawDates(top) {
      const ctx = this.ctx;
      const data = this.history;
      const n = data.length;
      const want = Math.min(6, n);
      const idx = [];
      for (let k = 0; k < want; k++) idx.push(Math.round((k * (n - 1)) / Math.max(1, want - 1)));
      this.xLabels = [];
      ctx.fillStyle = "#8b9bb0";
      ctx.font = "11px Tahoma";
      [...new Set(idx)].forEach((i) => {
        const d = data[i];
        const text = d.date_jalali || String(d.date || "");
        const xx = this._x(i, n);
        ctx.textAlign = i === n - 1 ? "right" : i === 0 ? "left" : "center";
        ctx.fillText(text, i === n - 1 ? this.w - 2 : i === 0 ? 2 : xx, top + 12);
        this.xLabels.push({ i, x: xx, text, date: d.date });
      });
      ctx.textAlign = "left";
    }

    _candles() {
      return this.history.filter((d) => d.close != null);
    }

    _drawPrice(top, height) {
      const ctx = this.ctx;
      const data = this.history;
      if (!data.length) return;
      let min = Infinity, max = -Infinity;
      data.forEach((d) => {
        [d.low, d.high, d.bb_upper, d.bb_lower].forEach((v) => {
          if (v != null) { min = Math.min(min, v); max = Math.max(max, v); }
        });
      });
      [min, max] = niceBounds(min, max);
      const n = data.length;
      const step = this.w / n;
      const bw = Math.max(1, step * 0.6);
      const x = (i) => this._x(i, n); // time runs left to right: newest bar on the RIGHT
      const y = (v) => top + height - ((v - min) / (max - min)) * height;

      // Bollinger band fill
      ctx.beginPath();
      let started = false;
      data.forEach((d, i) => {
        if (d.bb_upper == null) return;
        if (!started) { ctx.moveTo(x(i), y(d.bb_upper)); started = true; }
        else ctx.lineTo(x(i), y(d.bb_upper));
      });
      for (let i = data.length - 1; i >= 0; i--) {
        if (data[i].bb_lower != null) ctx.lineTo(x(i), y(data[i].bb_lower));
      }
      ctx.closePath();
      ctx.fillStyle = "rgba(56,139,253,0.08)";
      ctx.fill();

      // Candles
      data.forEach((d, i) => {
        if (d.open == null || d.close == null) return;
        const up = d.close >= d.open;
        ctx.strokeStyle = up ? "#2ea043" : "#da3633";
        ctx.fillStyle = up ? "#2ea043" : "#da3633";
        ctx.beginPath();
        ctx.moveTo(x(i), y(d.high));
        ctx.lineTo(x(i), y(d.low));
        ctx.stroke();
        const yo = y(d.open), yc = y(d.close);
        const topY = Math.min(yo, yc);
        const h = Math.max(1, Math.abs(yc - yo));
        ctx.fillRect(x(i) - bw / 2, topY, bw, h);
      });

      this._line(data, "sma20", x, y, "#d29922", 1.4);
      this._line(data, "sma50", x, y, "#388bfd", 1.4);

      if (this.opts.stop != null) {
        ctx.strokeStyle = "#da3633";
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.moveTo(0, y(this.opts.stop));
        ctx.lineTo(this.w, y(this.opts.stop));
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = "#da3633";
        ctx.font = "11px Tahoma";
        ctx.fillText("حد ضرر", 6, y(this.opts.stop) - 4);
      }

      // Price axis labels
      ctx.fillStyle = "#8b9bb0";
      ctx.font = "11px Tahoma";
      ctx.fillText(Math.round(max).toLocaleString("fa-IR"), 6, top + 12);
      ctx.fillText(Math.round(min).toLocaleString("fa-IR"), 6, top + height - 4);
    }

    _line(data, key, x, y, color, width) {
      const ctx = this.ctx;
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.beginPath();
      let started = false;
      data.forEach((d, i) => {
        if (d[key] == null) { started = false; return; }
        if (!started) { ctx.moveTo(x(i), y(d[key])); started = true; }
        else ctx.lineTo(x(i), y(d[key]));
      });
      ctx.stroke();
      ctx.lineWidth = 1;
    }

    _drawRsi(top, height) {
      const ctx = this.ctx;
      const data = this.history;
      const n = data.length;
      const step = this.w / n;
      const x = (i) => this._x(i, n);
      const y = (v) => top + height - (v / 100) * height;
      ctx.strokeStyle = "#2a3a4f";
      [30, 70].forEach((lv) => {
        ctx.beginPath(); ctx.moveTo(0, y(lv)); ctx.lineTo(this.w, y(lv)); ctx.stroke();
      });
      ctx.strokeStyle = "#d29922";
      ctx.beginPath();
      let started = false;
      data.forEach((d, i) => {
        if (d.rsi == null) { started = false; return; }
        if (!started) { ctx.moveTo(x(i), y(d.rsi)); started = true; }
        else ctx.lineTo(x(i), y(d.rsi));
      });
      ctx.stroke();
      ctx.fillStyle = "#8b9bb0";
      ctx.font = "10px Tahoma";
      ctx.fillText("RSI", 6, top + 12);
    }

    _drawMacd(top, height) {
      const ctx = this.ctx;
      const data = this.history;
      const n = data.length;
      const step = this.w / n;
      const x = (i) => this._x(i, n);
      let maxAbs = 1;
      data.forEach((d) => { if (d.macd_hist != null) maxAbs = Math.max(maxAbs, Math.abs(d.macd_hist)); });
      const mid = top + height / 2;
      const y = (v) => mid - (v / maxAbs) * (height / 2);
      ctx.strokeStyle = "#2a3a4f";
      ctx.beginPath(); ctx.moveTo(0, mid); ctx.lineTo(this.w, mid); ctx.stroke();
      const bw = Math.max(1, step * 0.6);
      data.forEach((d, i) => {
        if (d.macd_hist == null) return;
        ctx.fillStyle = d.macd_hist >= 0 ? "#2ea043" : "#da3633";
        const yv = y(d.macd_hist);
        ctx.fillRect(x(i) - bw / 2, Math.min(yv, mid), bw, Math.abs(yv - mid));
      });
      ctx.fillStyle = "#8b9bb0";
      ctx.font = "10px Tahoma";
      ctx.fillText("MACD", 6, top + 12);
    }
  }

  function drawSparkline(canvas, values, color) {
    if (!canvas) return;
    const ratio = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 90;
    const h = canvas.clientHeight || 26;
    canvas.width = w * ratio;
    canvas.height = h * ratio;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!values || values.length < 2) return;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    ctx.strokeStyle = color || "#388bfd";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    values.forEach((v, i) => {
      const x = (i / (values.length - 1)) * (w - 2) + 1;
      const y = h - 2 - ((v - min) / span) * (h - 4);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }

  function drawFlowChart(canvas, series) {
    if (!canvas) return;
    const ratio = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 800;
    const h = canvas.clientHeight || 320;
    canvas.width = w * ratio;
    canvas.height = h * ratio;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!series || series.length < 2) {
      ctx.fillStyle = "#8b9bb0";
      ctx.font = "13px Tahoma";
      ctx.fillText("داده جریان پول موجود نیست", 16, 30);
      return;
    }
    const flow = series.map((d) => d.cum_net_real_value);
    const price = series.map((d) => d.close).filter((v) => v != null);
    const drawLine = (values, color, normalize) => {
      const min = Math.min(...values);
      const max = Math.max(...values);
      const span = max - min || 1;
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      values.forEach((v, i) => {
        const x = (i / (values.length - 1)) * (w - 8) + 4;
        const y = h - 8 - ((v - min) / span) * (h - 16);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
    };
    drawLine(flow, "#2ea043");
    if (price.length >= 2) drawLine(price, "#388bfd");
    ctx.fillStyle = "#2ea043";
    ctx.font = "11px Tahoma";
    ctx.fillText("جریان خالص انباشته حقیقی", 8, 14);
    ctx.fillStyle = "#388bfd";
    ctx.fillText("قیمت", 8, 30);
  }

  global.SimpleChart = SimpleChart;
  global.drawSparkline = drawSparkline;
  global.drawFlowChart = drawFlowChart;
})(window);
