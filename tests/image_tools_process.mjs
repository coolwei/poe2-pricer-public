// 以真正的 image_tools.js 檢查檔頭判讀，以及處理完成或失敗後畫布都已釋放。
// 用法：node tests/image_tools_process.mjs <圖片>...；輸出每張圖片的 [寬, 高] 或 null
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../src/poe2_pricer/web/static/image_tools.js", import.meta.url), "utf8");

function load({ width = 3000, height = 2000, failEncode = false, sizes = [100] } = {}) {
  const canvases = [];
  const bitmap = { width, height, closed: false, close() { this.closed = true; } };
  const createElement = () => {
    const canvas = {
      width: 0, height: 0,
      getContext: () => ({
        fillRect() {}, drawImage() {},
        getImageData: (x, y, w, h) => ({ data: Uint8Array.from({ length: w * h * 4 }, (_, i) => [40, 120, 200, 255][i % 4]) }),
      }),
      toBlob: (done) => done(failEncode ? null : { size: sizes.length > 1 ? sizes.shift() : sizes[0] }),
    };
    canvases.push(canvas);
    return canvas;
  };
  const tools = vm.runInNewContext(`${source}\nImageTools`, {
    document: { createElement }, createImageBitmap: async () => bitmap,
  });
  return { tools, canvases, bitmap };
}

const released = ({ canvases, bitmap }) => bitmap.closed && canvases.every(({ width, height }) => !width && !height);
const file = { size: 9e6, type: "image/png" };
const big = 5 * 1024 * 1024;

for (const options of [{}, { sizes: [big, big, big, big, big, 100] }]) {
  const page = load(options);
  assert.equal((await page.tools.process(file)).processed, true);
  assert.ok(released(page));
}
const failing = load({ failEncode: true });
await assert.rejects(failing.tools.process(file, { x: 0, y: 0, width: 50, height: 50 }));
assert.ok(released(failing));
const huge = load({ width: 10000, height: 6000 });
await assert.rejects(huge.tools.process(file), { name: "ImageTooLargeError" });
assert.ok(released(huge));

const { tools } = load();
for (const bytes of [[], [0xff], [0xff, 0xd8, 0xff], [0x89, 0x50, 0x4e, 0x47]]) {
  assert.equal(tools.readSize(Uint8Array.from(bytes)), null);
}
assert.equal(await tools.withinPixelLimit(new Blob([new Uint8Array([1, 2, 3])])), true);
console.log(JSON.stringify(process.argv.slice(2).map((path) => {
  const size = tools.readSize(new Uint8Array(readFileSync(path)));
  return size && [size.width, size.height];
})));
