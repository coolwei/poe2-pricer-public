// 以最小的假 DOM 執行真正的 app.js，重現 /api/history、/api/appraise 與 DELETE 的反序回應。
// 用法：node tests/frontend_races.mjs [app.js 路徑]
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const path = process.argv[2] ?? new URL("../src/poe2_pricer/web/static/app.js", import.meta.url);
const source = readFileSync(path, "utf8");

class Element {
  constructor(tag = "div") {
    Object.assign(this, {
      tag, children: [], dataset: {}, listeners: {}, value: "", textContent: "", hidden: false, parent: null,
    });
  }
  get childElementCount() { return this.children.length; }
  get options() { return this.children; }
  detach(node) { node.remove(); node.parent = this; return node; }
  append(...nodes) { nodes.forEach((n) => this.children.push(this.detach(n))); }
  prepend(...nodes) { nodes.forEach((n) => this.detach(n)); this.children.unshift(...nodes); }
  replaceChildren(...nodes) {
    this.children.forEach((n) => { n.parent = null; });
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((n) => n !== this);
    this.parent = null;
  }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  fire(type) { return this.listeners[type]({ preventDefault() {} }); }
  setAttribute() {}
  removeAttribute() {}
  setPointerCapture() {}
  showModal() {}
  close() {}
  style = {};
  querySelectorAll() { return []; }
  get lastElementChild() { return this.children.at(-1); }
  focus() {}
}

const batch = (id) => ({
  batch_id: id, created_at_tw: `2026-01-0${id}T00:00:00+08:00`, realm: "intl", league: "S",
  results: [{ item: { name: `item ${id}` }, status: "ok" }],
});
const settle = () => new Promise((resolve) => setImmediate(resolve));

async function start() {
  const elements = {};
  let urls = 0;
  const realm = Object.assign(new Element("input"), { value: "intl" });
  const sentImages = [];
  const processing = []; // 尚未完成的圖片處理
  const pending = []; // 尚未回應的請求，由各情境決定抵達順序
  const context = {
    document: {
      getElementById: (id) => (elements[id] ??= new Element()),
      createElement: (tag) => new Element(tag),
      querySelector: () => realm,
      addEventListener() {},
    },
    window: { confirm: () => true },
    localStorage: { getItem: () => null, setItem() {} },
    FormData: class { append(name, value) { if (name === "images") sentImages.push(value); } },
    ImageTools: {
      process: (file, crop) => new Promise((resolve) => {
        processing.push({ crop, finish: (result) => { resolve(result); return settle(); } });
      }),
      withinPixelLimit: (file) => Promise.resolve(!file.tooManyPixels),
      formatBytes: (bytes) => `${bytes} B`,
    },
    fetch: (url, { method = "GET" } = {}) => {
      if (url.startsWith("/api/leagues")) return Promise.resolve(Response.json({ leagues: ["S"] }));
      return new Promise((resolve) => {
        pending.push({ key: `${method} ${url}`, reply: (body) => resolve(Response.json(body)) });
      });
    },
    setTimeout: () => 0, clearTimeout() {}, encodeURIComponent,
    URL: { createObjectURL: () => `blob:${++urls}`, revokeObjectURL() {} },
  };
  vm.runInNewContext(source, context);
  await settle();

  const page = {
    ids: () => elements.batches.children.map((node) => node.dataset.batchId).join(),
    async reply(key, body) {
      const index = pending.findIndex((request) => request.key.startsWith(key));
      assert.notEqual(index, -1, `沒有等待中的請求：${key}`);
      pending.splice(index, 1)[0].reply(body);
      await settle();
      await settle();
    },
    async submit() {
      elements.league.value = "S";
      elements.text.value = "item";
      elements.composer.fire("submit");
      await settle();
    },
    async reload() { elements["reload-history"].fire("click"); await settle(); },
    async clickDelete(id) {
      const section = elements.batches.children.find((node) => node.dataset.batchId === id);
      section.children[0].children[1].fire("click");
      await settle();
    },
    sentImages,
    processing,
    async addImage(...files) {
      elements.files.files = files;
      elements.files.fire("change");
      await settle();
    },
    async clickThumb(position) { elements.thumbs.children[0].children.at(position).fire("click"); await settle(); },
    // 開啟第一張圖的裁切視窗，框選左上角四分之一後套用
    async cropManually(buttonLabel) {
      const buttons = elements.thumbs.children[0].children;
      (buttonLabel ? buttons.find((node) => node.textContent === buttonLabel) : buttons[0]).fire("click");
      Object.assign(elements["crop-image"], {
        naturalWidth: 100, naturalHeight: 100,
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100 }),
      });
      const stage = elements["crop-stage"].listeners;
      const at = (position) => ({ button: 0, pointerId: 1, clientX: position, clientY: position, preventDefault() {} });
      stage.pointerdown(at(0));
      stage.pointermove(at(50));
      elements["crop-apply"].fire("click");
      await settle();
    },
    preview: () => elements.thumbs.children[0].children[0].children[0].src,
    thumb: () => elements.thumbs.children[0].children.map((node) => node.textContent),
    thumbCount: () => elements.thumbs.children.length,
    pendingKeys: () => pending.map(({ key }) => key),
    message: () => elements.message.textContent,
  };
  await page.reply("GET /api/history", [batch("1")]);
  assert.equal(page.ids(), "1");
  return page;
}

const scenarios = {
  async "一般送出：新批次在最上方"(page) {
    await page.submit();
    await page.reply("POST", batch("2"));
    assert.equal(page.ids(), "2,1");
    assert.match(page.message(), /完成，共 1 件/);
  },
  async "歷史先讀到新批次，鑑價回應才抵達：不重複且移到最上方"(page) {
    await page.submit();
    await page.reload();
    await page.reply("GET /api/history", [batch("3"), batch("2"), batch("1")]);
    await page.reply("POST", batch("2"));
    assert.equal(page.ids(), "2,3,1");
  },
  async "鑑價回應先抵達，歷史才回傳同一批次：不重複"(page) {
    await page.submit();
    await page.reload();
    await page.reply("POST", batch("2"));
    await page.reply("GET /api/history", [batch("2"), batch("1")]);
    assert.equal(page.ids(), "2,1");
  },
  async "鑑價回應抵達前已刪除：不重現"(page) {
    await page.submit();
    await page.reload();
    await page.reply("GET /api/history", [batch("2"), batch("1")]);
    await page.clickDelete("2");
    await page.reply("DELETE /api/history/2", { deleted: true });
    await page.reply("POST", batch("2"));
    assert.equal(page.ids(), "1");
  },
  async "刪除進行中鑑價回應抵達：刪除完成後消失"(page) {
    await page.submit();
    await page.reload();
    await page.reply("GET /api/history", [batch("2"), batch("1")]);
    await page.clickDelete("2");
    await page.reply("POST", batch("2"));
    await page.reply("DELETE /api/history/2", { deleted: true });
    assert.equal(page.ids(), "1");
  },
  async "刪除後舊的歷史回應抵達：不重現"(page) {
    await page.reload();
    await page.clickDelete("1");
    await page.reply("DELETE /api/history/1", { deleted: true });
    await page.reply("GET /api/history", [batch("1")]);
    assert.equal(page.ids(), "");
  },
  async "圖片處理中送出：等待完成並送出處理後的檔案"(page) {
    await page.addImage({ type: "image/png", size: 100 });
    await page.submit();
    assert.deepEqual(page.pendingKeys(), []);
    const blob = { size: 10 };
    await page.processing[0].finish({ blob, crop: { x: 0 }, processed: true });
    assert.deepEqual(page.sentImages, [blob]);
    await page.reply("POST", batch("2"));
    assert.equal(page.thumbCount(), 0);
  },
  async "圖片處理中送出後移除該圖片：不送出"(page) {
    await page.addImage({ type: "image/png", size: 100 });
    await page.submit();
    await page.clickThumb(-1);
    await page.processing[0].finish({ blob: { size: 10 }, crop: null, processed: true });
    assert.deepEqual(page.sentImages, []);
    assert.deepEqual(page.pendingKeys(), ["POST /api/appraise"]); // 只剩文字
  },
  async "自動裁切可切換為原圖僅壓縮，再切回自動裁切"(page) {
    await page.addImage({ type: "image/png", size: 100 });
    await page.processing[0].finish({ blob: { size: 10 }, crop: { x: 0 }, processed: true });
    assert.deepEqual(page.thumb().slice(1, 3), ["自動裁切 · 100 B → 10 B", "改用原圖（僅壓縮）"]);
    await page.clickThumb(2);
    assert.equal(page.processing[1].crop, null);
    await page.processing[1].finish({ blob: { size: 40 }, crop: null, processed: true });
    assert.deepEqual(page.thumb().slice(1, 3), ["已壓縮 · 100 B → 40 B", "改用自動裁切"]);
    await page.clickThumb(2);
    assert.equal(page.processing[2].crop, undefined);
  },
  async "瀏覽器無法處理圖片：送出原檔"(page) {
    const file = { type: "image/heic", size: 100 };
    await page.addImage(file);
    await page.processing[0].finish(Promise.reject(new Error("decode")));
    assert.match(page.thumb()[1], /將送出原檔/);
    await page.submit();
    assert.deepEqual(page.sentImages, [file]);
  },
  async "手動裁切失敗：阻止送出且不上傳原圖，重試成功後才送出"(page) {
    const file = { type: "image/png", size: 100 };
    await page.addImage(file);
    await page.processing[0].finish({ blob: { size: 40 }, crop: null, processed: true });
    await page.cropManually();
    assert.equal(page.processing[1].crop.width, 50);
    await page.submit(); // 裁切仍在進行時送出，也必須等結果並阻止
    await page.processing[1].finish(Promise.reject(new Error("encode")));
    assert.match(page.message(), /截圖 1 裁切失敗，尚未送出.*重試手動裁切.*改用原圖/);
    await page.submit();
    assert.deepEqual(page.sentImages, []);
    assert.deepEqual(page.pendingKeys(), []);
    assert.deepEqual(page.thumb().slice(2), ["重試手動裁切", "改用原圖（僅壓縮）", "移除"]);

    await page.cropManually("重試手動裁切");
    const blob = { size: 10 };
    await page.processing[2].finish({ blob, crop: page.processing[2].crop, processed: true });
    await page.submit();
    assert.deepEqual(page.sentImages, [blob]);
  },
  async "手動裁切失敗：明確改用原圖後才可送出"(page) {
    const file = { type: "image/png", size: 100 };
    await page.addImage(file);
    await page.processing[0].finish({ blob: file, crop: null, processed: false });
    await page.cropManually();
    await page.processing[1].finish(Promise.reject(new Error("decode")));
    await page.submit();
    assert.deepEqual(page.sentImages, []);
    await page.clickThumb(3);
    assert.equal(page.processing[2].crop, null);
    const blob = { size: 30 };
    await page.processing[2].finish({ blob, crop: null, processed: true });
    await page.submit();
    assert.deepEqual(page.sentImages, [blob]);
  },
  async "已裁切的圖片再次裁切失敗：保留上次結果並阻止送出"(page) {
    await page.addImage({ type: "image/png", size: 100 });
    await page.processing[0].finish({ blob: { size: 10 }, crop: { x: 0 }, processed: true });
    const before = page.preview();
    await page.cropManually();
    await page.processing[1].finish(Promise.reject(new Error("encode")));
    assert.equal(page.preview(), before);
    await page.submit();
    assert.deepEqual(page.sentImages, []);
  },
  async "切回自動裁切失敗：阻止送出，不退回原圖"(page) {
    await page.addImage({ type: "image/png", size: 100 });
    await page.processing[0].finish({ blob: { size: 10 }, crop: { x: 0 }, processed: true });
    await page.clickThumb(2);
    await page.processing[1].finish({ blob: { size: 40 }, crop: null, processed: true });
    await page.clickThumb(2);
    await page.processing[2].finish(Promise.reject(new Error("encode")));
    await page.submit();
    assert.deepEqual(page.sentImages, []);
  },
  async "超過 10 張或過大的檔案在加入時就略過"(page) {
    const file = { type: "image/png", size: 100 };
    await page.addImage(...Array(12).fill(file), { type: "image/png", size: 101 * 1024 * 1024 });
    assert.equal(page.thumbCount(), 10);
    assert.match(page.message(), /超過 100 MB.*最多 10 張截圖，已略過 2 張/);
    await page.addImage(file);
    assert.equal(page.thumbCount(), 10);
  },
  async "像素過多的圖片不解碼、不產生預覽且不能送出"(page) {
    await page.addImage({ type: "image/png", size: 100, tooManyPixels: true });
    assert.equal(page.processing.length, 0);
    assert.equal(page.preview(), undefined);
    await page.submit();
    assert.match(page.message(), /解析度過大/);
    assert.deepEqual(page.pendingKeys(), []);
  },
};

let failures = 0;
for (const [name, run] of Object.entries(scenarios)) {
  try {
    await run(await start());
    console.log(`ok - ${name}`);
  } catch (error) {
    failures += 1;
    console.log(`not ok - ${name}\n${error.message}`);
  }
}
process.exitCode = failures ? 1 : 0;
