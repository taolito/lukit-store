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

  const editor = document.getElementById("editor");
  const statusEl = document.getElementById("status");

  document.getElementById("btn-b64-enc").addEventListener("click", () => {
    const bytes = new TextEncoder().encode(editor.value);
    let bin = "";
    bytes.forEach((b) => (bin += String.fromCharCode(b)));
    editor.value = btoa(bin);
    statusEl.textContent = "Base64 编码完成";
  });

  document.getElementById("btn-b64-dec").addEventListener("click", () => {
    try {
      const bin = atob(editor.value.trim());
      const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
      editor.value = new TextDecoder().decode(bytes);
      statusEl.textContent = "Base64 解码完成";
    } catch (err) {
      statusEl.textContent = `解码失败：${err.message}`;
    }
  });

  document.getElementById("btn-url-enc").addEventListener("click", () => {
    editor.value = encodeURIComponent(editor.value);
    statusEl.textContent = "URL 编码完成";
  });

  document.getElementById("btn-url-dec").addEventListener("click", () => {
    try {
      editor.value = decodeURIComponent(editor.value);
      statusEl.textContent = "URL 解码完成";
    } catch (err) {
      statusEl.textContent = `URL 解码失败：${err.message}`;
    }
  });

  document.getElementById("btn-copy").addEventListener("click", async () => {
    try {
      await callGateway("clipboard.write", { text: editor.value });
      statusEl.textContent = "已复制到剪贴板";
    } catch (err) {
      statusEl.textContent = `复制失败：${err.message}`;
    }
  });
})();
