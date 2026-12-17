(function () {
  let reqSeq = 0;
  const pending = new Map();
  window.addEventListener("message", (e) => {
    const m = e.data;
    if (!m || m.type !== "lukit:response") return;
    const h = pending.get(m.reqId);
    if (!h) return;
    pending.delete(m.reqId);
    m.ok ? h.resolve(m.data) : h.reject(new Error(m.error));
  });
  const callGateway = (action, payload = {}) =>
    new Promise((resolve, reject) => {
      const reqId = ++reqSeq;
      pending.set(reqId, { resolve, reject });
      window.parent.postMessage({ type: "lukit:invoke", reqId, action, payload }, "*");
    });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      window.parent.postMessage({ type: "lukit:escape" }, "*");
    }
  });

  const input = document.getElementById("ts-input");
  const statusEl = document.getElementById("status");
  const outSec = document.getElementById("out-sec");
  const outMs = document.getElementById("out-ms");
  const outLocal = document.getElementById("out-local");
  const outIso = document.getElementById("out-iso");

  function renderDate(d) {
    if (Number.isNaN(d.getTime())) {
      statusEl.textContent = "无法识别的时间格式";
      return;
    }
    outSec.textContent = String(Math.floor(d.getTime() / 1000));
    outMs.textContent = String(d.getTime());
    outLocal.textContent = d.toLocaleString();
    outIso.textContent = d.toISOString();
    statusEl.textContent = "转换成功";
  }

  function parseInput(raw) {
    const s = raw.trim();
    if (!s) return;
    if (/^-?\d+$/.test(s)) {
      const num = Number(s);
      renderDate(new Date(s.length <= 10 ? num * 1000 : num));
    } else {
      renderDate(new Date(s));
    }
  }

  input.addEventListener("input", () => parseInput(input.value));
  document.getElementById("btn-now").addEventListener("click", () => {
    const now = new Date();
    input.value = String(Math.floor(now.getTime() / 1000));
    renderDate(now);
  });
  document.getElementById("btn-paste").addEventListener("click", async () => {
    try {
      const res = await callGateway("clipboard.read");
      input.value = res.text || "";
      parseInput(input.value);
    } catch (err) {
      statusEl.textContent = `读取剪贴板失败：${err.message}`;
    }
  });
  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.copy);
      try {
        await callGateway("clipboard.write", { text: target.textContent });
        statusEl.textContent = `已复制：${target.textContent}`;
      } catch (err) {
        statusEl.textContent = `复制失败：${err.message}`;
      }
    });
  });

  renderDate(new Date());
})();
