// 以真正的 image_tools.js 偵測裝備框，供 pytest 與後端結果比對。
// 用法：node tests/image_tools_detect.mjs <原圖寬> <原圖高> <RGBA 檔案>
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../src/poe2_pricer/web/static/image_tools.js", import.meta.url), "utf8");
const tools = vm.runInNewContext(`${source}\nImageTools`);
const [width, height] = process.argv.slice(2, 4).map(Number);
const size = tools.analysisSize(width, height);
const pixels = readFileSync(process.argv[4]);
if (pixels.length !== size.width * size.height * 4) throw new Error(`分析解析度不一致：${JSON.stringify(size)}`);
console.log(JSON.stringify(tools.detectTooltipArea(pixels, width, height)));
