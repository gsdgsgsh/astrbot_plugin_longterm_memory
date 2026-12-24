/* 星图渲染器 Node 端自测：投影 / 拾取 / 缩放 / 平移 / 旋转复位。
 *
 * 不依赖浏览器：用极简的 canvas / document / window stub 驱动真实渲染器。
 * 运行：node tests/test_starmap_renderer.js
 */
"use strict";

const path = require("path");

/* ---------- 极简 canvas stub ---------- */
function makeGradient() {
  return { addColorStop() {} };
}

function makeCtx() {
  return {
    canvas: null,
    globalAlpha: 1,
    globalCompositeOperation: "source-over",
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    lineCap: "butt",
    font: "",
    textAlign: "",
    textBaseline: "",
    save() {}, restore() {}, translate() {}, rotate() {}, scale() {},
    setTransform() {}, clearRect() {}, fillRect() {}, beginPath() {}, closePath() {},
    moveTo() {}, lineTo() {}, arc() {}, fill() {}, stroke() {}, clip() {},
    setLineDash() {}, drawImage() {}, fillText() {},
    measureText() { return { width: 10 }; },
    createLinearGradient: makeGradient,
    createRadialGradient: makeGradient
  };
}

const sharedCtx = makeCtx();

function makeCanvas(w, h) {
  const listeners = Object.create(null);
  return {
    width: 1,
    height: 1,
    style: {},
    classList: { add() {}, remove() {}, contains() { return false; } },
    parentNode: null,
    getContext() { return sharedCtx; },
    getBoundingClientRect() { return { left: 0, top: 0, width: w, height: h }; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      const arr = listeners[type] || [];
      const i = arr.indexOf(fn);
      if (i >= 0) arr.splice(i, 1);
    },
    setPointerCapture() {},
    releasePointerCapture() {},
    dispatch(type, ev) {
      (listeners[type] || []).slice().forEach((fn) => fn(ev));
    }
  };
}

/* ---------- 加载真实渲染器 ---------- */
const rafQueue = [];
global.window = {
  devicePixelRatio: 1,
  requestAnimationFrame(fn) { rafQueue.push(fn); return rafQueue.length; },
  cancelAnimationFrame() {},
  setTimeout() { return 0; },
  clearTimeout() {},
  addEventListener() {},
  removeEventListener() {}
};
global.document = {
  createElement() { return makeCanvas(300, 150); }
};

require(path.resolve(__dirname, "../pages/memory/starmap.js"));
const MemoryStarMap = global.window.MemoryStarMap;

/* ---------- 断言 ---------- */
let failed = 0;
let passed = 0;

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

function approx(actual, expected, msg, eps) {
  if (Math.abs(actual - expected) > (eps === undefined ? 0.01 : eps)) {
    throw new Error(msg + " (expected " + expected + ", got " + actual + ")");
  }
}

function test(name, fn) {
  try {
    fn();
    passed += 1;
    console.log("  ok   " + name);
  } catch (e) {
    failed += 1;
    console.log("  FAIL " + name + ": " + (e && e.message ? e.message : e));
  }
}

/* ---------- 测试夹具 ---------- */
function makeInstance() {
  const canvas = makeCanvas(800, 600);
  const parent = {
    clientWidth: 800,
    clientHeight: 600,
    getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
    appendChild() {},
    removeChild() {}
  };
  canvas.parentNode = parent;
  const events = { hover: null, select: null };
  const inst = MemoryStarMap.create(canvas, {
    onHover(node, pos) { events.hover = node ? { node: node, pos: pos } : null; },
    onSelect(node) { events.select = node; }
  });
  const dbg = inst._debug();
  inst.setData({
    avatar: { text: "T", hue: 210 },
    nodes: [
      { id: "n1", text: "记忆一", x: 0.45, y: 0, z: 0, ts: 1700000000, age_days: 1,
        importance: 3, salience: 0.5, stability: 10, access_count: 1, tags: [],
        size: 1.0, brightness: 0.8 },
      { id: "n2", text: "记忆二", x: -0.45, y: 0, z: 0, ts: 1690000000, age_days: 10,
        importance: 5, salience: 0.8, stability: 30, access_count: 3, tags: [],
        size: 1.4, brightness: 1.0 },
      { id: "n3", text: "记忆三", x: 0, y: 0.4, z: 0.2, ts: 1680000000, age_days: 30,
        importance: 2, salience: 0.3, stability: 5, access_count: 0, tags: [],
        size: 0.8, brightness: 0.5 }
    ]
  });
  dbg.draw();
  return { canvas, inst, dbg, events };
}

function pointer(canvas, type, x, y, id) {
  canvas.dispatch(type, {
    button: 0,
    clientX: x,
    clientY: y,
    pointerId: id || 1,
    preventDefault() {}
  });
}

/* ---------- 用例 ---------- */
test("初始视图：尺寸 / 头像居中 / 默认关闭自动旋转", function () {
  const { dbg } = makeInstance();
  const st = dbg.state();
  assert(st.viewW === 800 && st.viewH === 600, "画布尺寸不对");
  approx(st.zoom, 1.2, "初始 zoom");
  assert(st.autoRotate === false, "默认不应自动旋转");
  const c = dbg.project(0, 0, 0);
  approx(c.sx, 400, "头像 x 应在画布中心");
  approx(c.sy, 300, "头像 y 应在画布中心");
});

test("投影：右侧节点的屏幕 x 应大于中心", function () {
  const { dbg } = makeInstance();
  const p = dbg.project(0.45, 0, 0);
  assert(p.sx > 400, "右侧节点应投影在中心右侧");
  assert(p.ps > 0, "perspective 必须为正");
});

test("拾取：命中节点 / 空白处返回空", function () {
  const { dbg } = makeInstance();
  const p = dbg.project(0.45, 0, 0);
  const hit = dbg.pick(p.sx, p.sy);
  assert(hit && hit.node.id === "n1", "应命中 n1");
  assert(dbg.pick(10, 10) === null, "空白处不应命中");
});

test("悬停：显示节点并切成 pointer；头像处保持 grab", function () {
  const { canvas, dbg, events } = makeInstance();
  const p = dbg.project(0.45, 0, 0);
  pointer(canvas, "pointermove", p.sx, p.sy);
  assert(events.hover && events.hover.node.id === "n1", "悬停应触发 onHover");
  assert(canvas.style.cursor === "pointer", "悬停节点应为 pointer");
  pointer(canvas, "pointermove", 400, 300);
  assert(events.hover === null, "头像处不应有节点 hover");
  assert(canvas.style.cursor === "grab", "头像/空白应为 grab");
});

test("缩放：zoomBy 放大后节点离中心更远，复位后还原", function () {
  const { inst, dbg } = makeInstance();
  const before = dbg.project(0.45, 0, 0);
  const d0 = Math.hypot(before.sx - 400, before.sy - 300);
  inst.zoomBy(1.5);
  dbg.draw();
  const after = dbg.project(0.45, 0, 0);
  const d1 = Math.hypot(after.sx - 400, after.sy - 300);
  assert(d1 > d0 * 1.2, "放大后距离应明显增加");
  dbg.reset();
  dbg.draw();
  approx(dbg.state().zoom, 1.2, "复位 zoom");
  const back = dbg.project(0.45, 0, 0);
  approx(Math.hypot(back.sx - 400, back.sy - 300), d0, "复位后距离应还原", 0.2);
});

test("平移：从头像拖动会整体移动，节点拾取跟随", function () {
  const { canvas, dbg } = makeInstance();
  pointer(canvas, "pointerdown", 400, 300, 7);
  pointer(canvas, "pointermove", 480, 340, 7);
  pointer(canvas, "pointerup", 480, 340, 7);
  let st = dbg.state();
  approx(st.panX, 80, "panX");
  approx(st.panY, 40, "panY");
  dbg.draw();
  const c = dbg.project(0, 0, 0);
  approx(c.sx, 480, "头像跟随平移 x");
  approx(c.sy, 340, "头像跟随平移 y");
  const p = dbg.project(0.45, 0, 0);
  const hit = dbg.pick(p.sx, p.sy);
  assert(hit && hit.node.id === "n1", "平移后仍能命中 n1");
});

test("平移限制：拖出画布会被夹住", function () {
  const { canvas, dbg } = makeInstance();
  pointer(canvas, "pointerdown", 400, 300, 9);
  pointer(canvas, "pointermove", 4000, 3000, 9);
  pointer(canvas, "pointerup", 4000, 3000, 9);
  const st = dbg.state();
  assert(st.panX <= 800 * 0.45 + 0.01, "panX 超限");
  assert(st.panY <= 600 * 0.45 + 0.01, "panY 超限");
});

test("旋转：从空白拖动只改视角，不改平移", function () {
  const { canvas, dbg } = makeInstance();
  const st0 = dbg.state();
  pointer(canvas, "pointerdown", 720, 80, 11);
  pointer(canvas, "pointermove", 780, 50, 11);
  pointer(canvas, "pointerup", 780, 50, 11);
  const st1 = dbg.state();
  assert(st1.yaw !== st0.yaw && st1.pitch !== st0.pitch, "视角应变化");
  approx(st1.panX, 0, "旋转不应产生平移 x");
  approx(st1.panY, 0, "旋转不应产生平移 y");
});

test("双击复位：清空平移并回到初始视角", function () {
  const { canvas, dbg } = makeInstance();
  pointer(canvas, "pointerdown", 400, 300, 13);
  pointer(canvas, "pointermove", 460, 330, 13);
  pointer(canvas, "pointerup", 460, 330, 13);
  assert(dbg.state().panX !== 0, "先产生平移");
  canvas.dispatch("dblclick", {});
  const st = dbg.state();
  approx(st.panX, 0, "复位 panX");
  approx(st.panY, 0, "复位 panY");
  approx(st.zoom, 1.2, "复位 zoom");
});

test("空数据：拾取返回空且不崩", function () {
  const { inst, dbg } = makeInstance();
  inst.setData({ nodes: [], avatar: { text: "空", hue: 200 } });
  dbg.draw();
  assert(dbg.pick(400, 300) === null, "空数据不应命中节点");
  assert(inst.setData({ nodes: [] }) === 0, "setData 应返回 0");
});

console.log("\n" + (failed ? "FAILED" : "ALL PASSED") + ": " + passed + "/" + (passed + failed));
process.exit(failed ? 1 : 0);
