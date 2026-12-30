"use strict";

// 截圖的裝備框偵測、裁切與壓縮，全部在瀏覽器內完成。
// 偵測演算法與常數必須與後端 parser/image_preprocess.py 一致；測試會比對兩者的結果。
const ImageTools = (() => {
  const MAX_SIDE = 2400;
  const TARGET_BYTES = 3.5 * 1024 * 1024;
  const MAX_PIXELS = 50_000_000; // 與後端一致
  const HEADER_BYTES = 1024 * 1024; // JPEG 的尺寸位於 EXIF、ICC 等區段之後
  const SMALL_BYTES = 1024 * 1024; // 不超過此大小的原檔不值得為了壓縮損失畫質

  const ANALYSIS_SHORT_SIDE = 900;
  const ANALYSIS_LONG_SIDE = 4000;
  const CELL = 8;
  const DARK_LUMA = 48;
  const EDGE_DELTA = 40;
  const MIN_EDGE = 0.08;
  const MIN_DARK = 0.25;
  const GAP_X = 3;
  const GAP_Y = 4;
  const MIN_CROP_SOURCE = 1000;
  const MAX_CROP_AREA = 0.7;
  const PADDING = 0.04;

  // ---------- 偵測（純運算，不使用 DOM） ----------
  function analysisSize(width, height) {
    const scale = Math.min(1, ANALYSIS_SHORT_SIDE / Math.min(width, height), ANALYSIS_LONG_SIDE / Math.max(width, height));
    return { scale, width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
  }

  // `pixels` 為縮至 analysisSize 的 RGBA；回傳原圖座標 { x, y, width, height }，沒有把握時回傳 null。
  function detectTooltipArea(pixels, sourceWidth, sourceHeight) {
    if (Math.max(sourceWidth, sourceHeight) < MIN_CROP_SOURCE) return null;
    const { scale, width, height } = analysisSize(sourceWidth, sourceHeight);
    const cols = Math.floor(width / CELL);
    const rows = Math.floor(height / CELL);
    if (!cols || !rows) return null;

    const edges = new Uint8Array(width * height);
    const darkCells = new Float32Array(cols * rows);
    const edgeCells = new Float32Array(cols * rows);
    for (let y = 0; y < rows * CELL; y += 1) {
      let previous = null;
      for (let x = 0; x < cols * CELL; x += 1) {
        const at = (y * width + x) * 4;
        const luma = (pixels[at] * 19595 + pixels[at + 1] * 38470 + pixels[at + 2] * 7471 + 32768) >> 16;
        const cell = Math.floor(y / CELL) * cols + Math.floor(x / CELL);
        if (luma < DARK_LUMA) darkCells[cell] += 1 / (CELL * CELL);
        if (previous !== null && Math.abs(luma - previous) > EDGE_DELTA) {
          edges[y * width + x] = 1;
          edgeCells[cell] += 1 / (CELL * CELL);
        }
        previous = luma;
      }
    }

    const isText = edgeCells.map((edge, index) => (edge >= MIN_EDGE && darkCells[index] >= MIN_DARK ? 1 : 0));
    const blocks = [];
    let confident = false;
    for (const block of groupCells(isText, cols, rows)) {
      const blockCols = block.right - block.left;
      const blockRows = block.bottom - block.top;
      if (blockCols < 10 || blockRows < 3) continue;
      let darkness = 0;
      for (let row = block.top; row < block.bottom; row += 1) {
        for (let col = block.left; col < block.right; col += 1) darkness += darkCells[row * cols + col];
      }
      darkness /= blockCols * blockRows;
      const lines = countLines(edges, width, block);
      // 較弱的文字區塊也併入範圍：寧可多留，不可切掉沒把握的裝備框。
      if (darkness >= 0.45 && lines >= 3) {
        blocks.push({ ...block, ...extendPanel(darkCells, cols, block) });
        confident ||= blockCols >= 12 && blockRows >= 8 && darkness >= 0.55 && lines >= 4;
      }
    }
    if (!confident) return null;

    const padding = PADDING * Math.max(sourceWidth, sourceHeight);
    const toSource = CELL / scale;
    const x = Math.max(0, Math.trunc(Math.min(...blocks.map((b) => b.left)) * toSource - padding));
    const y = Math.max(0, Math.trunc(Math.min(...blocks.map((b) => b.top)) * toSource - padding));
    const right = Math.min(sourceWidth, Math.trunc(Math.max(...blocks.map((b) => b.right)) * toSource + padding));
    const bottom = Math.min(sourceHeight, Math.trunc(Math.max(...blocks.map((b) => b.bottom)) * toSource + padding));
    const area = { x, y, width: right - x, height: bottom - y };
    return area.width * area.height <= MAX_CROP_AREA * sourceWidth * sourceHeight ? area : null;
  }

  // 把鄰近的文字格合併成區塊。
  function groupCells(isText, cols, rows) {
    const remaining = Uint8Array.from(isText);
    const groups = [];
    for (let start = 0; start < remaining.length; start += 1) {
      if (!remaining[start]) continue;
      remaining[start] = 0;
      const stack = [start];
      const group = { left: cols, top: rows, right: 0, bottom: 0 };
      while (stack.length) {
        const index = stack.pop();
        const row = Math.floor(index / cols);
        const col = index % cols;
        group.left = Math.min(group.left, col);
        group.right = Math.max(group.right, col + 1);
        group.top = Math.min(group.top, row);
        group.bottom = Math.max(group.bottom, row + 1);
        for (let r = Math.max(0, row - GAP_Y); r < Math.min(rows, row + GAP_Y + 1); r += 1) {
          for (let c = Math.max(0, col - GAP_X); c < Math.min(cols, col + GAP_X + 1); c += 1) {
            if (!remaining[r * cols + c]) continue;
            remaining[r * cols + c] = 0;
            stack.push(r * cols + c);
          }
        }
      }
      groups.push(group);
    }
    return groups;
  }

  // 沿黑底把左右邊界延伸到裝備框邊緣（名稱可能比詞綴更寬），每側最多延伸文字寬度的一半。
  function extendPanel(darkCells, cols, { left, top, right, bottom }) {
    const limit = Math.floor((right - left) / 2);
    const isDark = (col) => {
      let sum = 0;
      for (let row = top; row < bottom; row += 1) sum += darkCells[row * cols + col];
      return sum >= 0.7 * (bottom - top);
    };
    let start = left;
    let end = right;
    while (start > Math.max(0, left - limit) && isDark(start - 1)) start -= 1;
    while (end < Math.min(cols, right + limit) && isDark(end)) end += 1;
    return { left: start, right: end };
  }

  // 分成 4 個直欄計算文字行數並取最大值，避免並排裝備框的行距互相填滿。
  function countLines(edges, width, { left, top, right, bottom }) {
    const strip = Math.floor(((right - left) * CELL) / 4);
    let best = 0;
    for (let index = 0; index < 4; index += 1) {
      const from = left * CELL + index * strip;
      let lines = 0;
      let height = 0;
      for (let y = top * CELL; y <= bottom * CELL; y += 1) {
        let ink = 0;
        if (y < bottom * CELL) for (let x = from; x < from + strip; x += 1) ink += edges[y * width + x];
        if (ink >= MIN_EDGE * strip) {
          height += 1;
          continue;
        }
        if (height >= 4 && height <= 40) lines += 1;
        height = 0;
      }
      best = Math.max(best, lines);
    }
    return best;
  }

  // ---------- 解碼前檢查 ----------
  // 由檔頭讀出 { width, height }；格式不認得或檔頭不完整時回傳 null。
  function readSize(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const tag = (at, length) => String.fromCharCode(...bytes.subarray(at, at + length));
    try {
      if (tag(1, 3) === "PNG") return { width: view.getUint32(16), height: view.getUint32(20) };
      if (tag(0, 3) === "GIF") return { width: view.getUint16(6, true), height: view.getUint16(8, true) };
      if (tag(0, 2) === "BM" && view.getUint32(14, true) >= 40) {
        return { width: Math.abs(view.getInt32(18, true)), height: Math.abs(view.getInt32(22, true)) };
      }
      if (tag(0, 4) === "RIFF" && tag(8, 4) === "WEBP") return readWebpSize(view, tag(12, 4));
      if (view.getUint16(0) === 0xffd8) return readJpegSize(view);
    } catch (error) {
      if (!(error instanceof RangeError)) throw error; // RangeError：檔頭不完整
    }
    return null;
  }

  function readWebpSize(view, kind) {
    if (kind === "VP8X") {
      const uint24 = (at) => view.getUint16(at, true) | (view.getUint8(at + 2) << 16);
      return { width: uint24(24) + 1, height: uint24(27) + 1 };
    }
    if (kind === "VP8L") {
      const bits = view.getUint32(21, true);
      return { width: (bits & 0x3fff) + 1, height: ((bits >>> 14) & 0x3fff) + 1 };
    }
    return { width: view.getUint16(26, true) & 0x3fff, height: view.getUint16(28, true) & 0x3fff };
  }

  function readJpegSize(view) {
    let at = 2;
    for (;;) {
      if (view.getUint8(at) !== 0xff) return null;
      const marker = view.getUint8(at + 1);
      if (marker === 0xff) { // 填充位元組
        at += 1;
        continue;
      }
      // SOF0–SOF15，排除同區間的 DHT、JPG、DAC
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        return { width: view.getUint16(at + 7), height: view.getUint16(at + 5) };
      }
      at += 2 + view.getUint16(at + 2);
    }
  }

  const tooManyPixels = ({ width, height }) => width * height > MAX_PIXELS;

  // 只讀檔頭，不解碼；無法判讀時視為通過，由 process 在解碼後再檢查。
  async function withinPixelLimit(file) {
    const size = readSize(new Uint8Array(await file.slice(0, HEADER_BYTES).arrayBuffer()));
    return !size || !tooManyPixels(size);
  }

  // ---------- 瀏覽器影像處理 ----------
  // 不等垃圾回收，立即釋放畫布的像素記憶體。
  function release(canvas) {
    canvas.width = 0;
    canvas.height = 0;
  }

  function draw(source, area, width, height) {
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d");
    if (!context) throw new Error("無法使用 canvas");
    context.fillStyle = "#000"; // JPEG 沒有透明度
    context.fillRect(0, 0, width, height);
    context.imageSmoothingQuality = "high";
    context.drawImage(source, area.x, area.y, area.width, area.height, 0, 0, width, height);
    return { canvas, context };
  }

  // 部分瀏覽器的防追蹤功能會讓 canvas 輸出亂數；此時不可使用處理結果。
  let canvasTrusted;
  function canUseCanvas() {
    if (canvasTrusted === undefined) {
      const canvas = document.createElement("canvas");
      canvas.width = 16;
      canvas.height = 16;
      const context = canvas.getContext("2d");
      if (!context) return false;
      context.fillStyle = "rgb(40, 120, 200)";
      context.fillRect(0, 0, 16, 16);
      const { data } = context.getImageData(0, 0, 16, 16);
      release(canvas);
      canvasTrusted = data.every((value, index) => Math.abs(value - [40, 120, 200, 255][index % 4]) <= 8);
    }
    return canvasTrusted;
  }

  function encode(canvas, quality) {
    return new Promise((resolve, reject) => {
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("圖片壓縮失敗"))), "image/jpeg", quality);
    });
  }

  // `crop`：undefined 為自動偵測、null 為完整畫面、或指定範圍。
  // 回傳 { blob, crop, processed }；瀏覽器無法解碼或 canvas 不可用時拋出例外，
  // 解析度過大時例外的 name 為 ImageTooLargeError。
  async function process(file, crop) {
    if (!canUseCanvas()) throw new Error("canvas 不可用");
    const bitmap = await createImageBitmap(file);
    let canvas = null;
    try {
      if (tooManyPixels(bitmap)) throw Object.assign(new Error("解析度過大"), { name: "ImageTooLargeError" });
      const full = { x: 0, y: 0, width: bitmap.width, height: bitmap.height };
      if (crop === undefined) {
        const size = analysisSize(full.width, full.height);
        const analysis = draw(bitmap, full, size.width, size.height);
        const pixels = analysis.context.getImageData(0, 0, size.width, size.height).data;
        release(analysis.canvas);
        crop = detectTooltipArea(pixels, full.width, full.height);
      }
      const area = crop ?? full;
      let scale = Math.min(1, MAX_SIDE / Math.max(area.width, area.height));
      let quality = 0.9;
      const render = () => draw(
        bitmap, area, Math.max(1, Math.round(area.width * scale)), Math.max(1, Math.round(area.height * scale)),
      ).canvas;
      canvas = render();
      let blob = await encode(canvas, quality);
      while (blob.size > TARGET_BYTES) {
        if (quality > 0.75) {
          quality -= 0.08;
        } else {
          scale *= 0.8;
          release(canvas);
          canvas = render();
        }
        blob = await encode(canvas, quality);
      }
      const keepOriginal = !crop && scale === 1 && file.size <= Math.min(TARGET_BYTES, Math.max(SMALL_BYTES, blob.size))
        && /^image\/(png|jpeg|webp)$/.test(file.type);
      return keepOriginal ? { blob: file, crop: null, processed: false } : { blob, crop, processed: true };
    } finally {
      if (canvas) release(canvas);
      bitmap.close();
    }
  }

  function formatBytes(bytes) {
    return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }

  return { analysisSize, detectTooltipArea, readSize, withinPixelLimit, process, formatBytes };
})();
