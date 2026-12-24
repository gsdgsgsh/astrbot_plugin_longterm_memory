/* 记忆星图 · 零依赖 3D 点云渲染器（Canvas 2D 手写投影）
 *
 * 由 app.js 在「记忆 → 星图」视图里调用：
 *   var inst = window.MemoryStarMap.create(canvas, {
 *     onHover: function (node, pos) {},   // pos = {x, y} 画布内坐标
 *     onSelect: function (node) {}
 *   });
 *   inst.setData(apiData);
 *   inst.destroy();
 *
 * 性能要点：
 * - 所有绘制由 requestAnimationFrame 统一节流（每帧最多画一次，不会因 pointermove 高频重绘）
 * - 同色节点按「透明度档位」批量 path 填充，避免 400+ 次 fillStyle/globalAlpha 切换
 * - 放射线合并成单条 path 一次描边；参考环只做纯数学投影
 * - 默认关闭自动旋转（省电、也不干扰阅读）；拖拽松手有惯性，但会快速衰减
 */
(function () {
  "use strict";

  // 重要度配色由每个整体风格自带（见 THEMES[*].palette）
  // 整体风格（只改星空底色/星云/银河/氛围光/参考环，不改记忆点的重要度配色）
  var THEMES = {
    deep: {
      label: "深空蓝",
      bg: ["#03050c", "#070b18", "#02030a"],
      nebulas: [
        [0.26, 0.38, 0.62, "52,96,190", 0.30],
        [0.74, 0.60, 0.55, "120,70,190", 0.26],
        [0.56, 0.16, 0.46, "40,140,150", 0.20],
        [0.16, 0.78, 0.42, "70,90,200", 0.18]
      ],
      band: "150,170,255",
      core: "80,110,255",
      ambient: "70,100,210",
      ring: "120,165,230",
      stars: ["255,236,205", "185,205,255", "226,236,255"],
      palette: ["#58a6ff", "#39c5bb", "#ffd166", "#ff9f43", "#ff6b6b"]
    },
    aurora: {
      label: "极光绿",
      bg: ["#02080b", "#05141a", "#01050a"],
      nebulas: [
        [0.22, 0.30, 0.62, "30,190,150", 0.24],
        [0.70, 0.58, 0.55, "50,120,220", 0.16],
        [0.55, 0.16, 0.46, "140,230,150", 0.11],
        [0.14, 0.76, 0.42, "60,210,200", 0.12]
      ],
      band: "120,255,200",
      core: "60,220,190",
      ambient: "60,200,180",
      ring: "110,220,200",
      stars: ["255,240,200", "180,255,235", "230,255,248"],
      palette: ["#4de1c1", "#5cc8ff", "#b8e986", "#ffd166", "#ff7ab8"],
      avatarHue: 160
    },
    rose: {
      label: "玫瑰金",
      bg: ["#0b0408", "#17070e", "#070206"],
      nebulas: [
        [0.24, 0.36, 0.60, "210,90,130", 0.22],
        [0.72, 0.58, 0.52, "150,70,190", 0.15],
        [0.50, 0.18, 0.44, "240,150,90", 0.11],
        [0.16, 0.76, 0.40, "190,80,120", 0.11]
      ],
      band: "255,180,200",
      core: "255,150,170",
      ambient: "230,120,150",
      ring: "230,160,180",
      stars: ["255,235,215", "255,205,225", "255,240,245"],
      palette: ["#ffc2d8", "#ffb37a", "#ffe08a", "#ff7a9c", "#e05bff"],
      avatarHue: 335
    },
    violet: {
      label: "紫罗兰",
      bg: ["#07040f", "#110a22", "#05030c"],
      nebulas: [
        [0.24, 0.36, 0.62, "120,80,220", 0.22],
        [0.72, 0.58, 0.54, "200,80,180", 0.16],
        [0.52, 0.18, 0.46, "90,120,240", 0.12],
        [0.16, 0.76, 0.42, "160,90,230", 0.12]
      ],
      band: "190,160,255",
      core: "150,120,255",
      ambient: "140,110,240",
      ring: "180,150,240",
      stars: ["255,235,220", "210,200,255", "240,236,255"],
      palette: ["#9db7ff", "#c08bff", "#ffd166", "#ff8f6b", "#ff5f9e"],
      avatarHue: 265
    },
    mono: {
      label: "银白",
      bg: ["#05070a", "#0c1016", "#030407"],
      nebulas: [
        [0.24, 0.36, 0.60, "150,170,200", 0.14],
        [0.72, 0.58, 0.52, "120,140,175", 0.10],
        [0.52, 0.18, 0.44, "170,185,210", 0.08],
        [0.16, 0.76, 0.40, "130,150,180", 0.08]
      ],
      band: "210,225,245",
      core: "180,200,230",
      ambient: "160,180,210",
      ring: "170,190,215",
      stars: ["255,250,240", "215,230,250", "240,248,255"],
      palette: ["#8296ad", "#a9b9cc", "#cfd9e6", "#edf3fa", "#fff4e0"],
      avatarHue: 210
    }
  };
  var THEME_ORDER = ["deep", "aurora", "rose", "violet", "mono"];
  var ALPHA_LEVELS = [0.28, 0.46, 0.66, 0.88];
  var CAM_Z = 3.2;
  var CAM_Z_STRETCH = 0.9;
  var MIN_ZOOM = 0.55;
  var MAX_ZOOM = 2.6;
  var AUTO_SPEED = 0.0022;
  var INERTIA_DAMP = 0.90;
  var MIN_VEL = 0.00012;
  var RING_STEPS = 72;

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }

  // 稳定的伪随机数（星空每次重建都一致，不会闪）
  function mulberry32(a) {
    return function () {
      a |= 0;
      a = a + 0x6D2B79F5 | 0;
      var t = Math.imul(a ^ a >>> 15, 1 | a);
      t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
      return ((t ^ t >>> 14) >>> 0) / 4294967296;
    };
  }

  function hexToRgb(hex) {
    var h = String(hex || "").replace("#", "");
    return [parseInt(h.substring(0, 2), 16) || 0,
            parseInt(h.substring(2, 4), 16) || 0,
            parseInt(h.substring(4, 6), 16) || 0];
  }

  // 三个正交参考圆（世界坐标单位圆），建一次复用
  var RINGS = (function () {
    var out = [];
    var planes = [
      function (c, s) { return [c, 0, s]; },   // XZ 赤道
      function (c, s) { return [c, s, 0]; },   // XY
      function (c, s) { return [0, c, s]; }    // YZ
    ];
    for (var k = 0; k < planes.length; k++) {
      var pts = [];
      for (var i = 0; i <= RING_STEPS; i++) {
        var a = (i / RING_STEPS) * Math.PI * 2;
        pts.push(planes[k](Math.cos(a) * 0.98, Math.sin(a) * 0.98));
      }
      out.push(pts);
    }
    return out;
  })();

  function create(canvas, opts) {
    opts = opts || {};
    var ctx = canvas.getContext("2d");
    if (!ctx) return null;

    var dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    var viewW = 320, viewH = 320;
    var nodes = [];
    var avatar = { text: "记", hue: 220 };
    var yaw = -0.6, pitch = -0.28, zoom = 1.2;   // 球体初始视角
    var autoRotate = false;              // 默认不自动旋转
    var velYaw = 0, velPitch = 0;        // 拖拽惯性
    var dragging = false;
    var dragMode = null;        // "rotate" | "pan"
    var dragMoved = 0;
    var panX = 0, panY = 0;     // 整体平移（拖头像）
    var lastX = 0, lastY = 0;
    var hoveredId = null;
    var selectedId = null;
    var projected = [];
    var raf = 0;
    var dirty = true;
    var destroyed = false;
    var resizeObs = null;
    var resizeTimer = 0;
    var starRebuildTimer = 0;
    var starCanvas = null;      // 离屏星空背景（星云/银河/星星），每帧只贴图
    var starW = 0, starH = 0;
    var spriteCache = {};       // 星点样式 -> { normal: [], bright: [] }
    var starStyle = "soft";     // 当前星点样式：soft/sparkle/diamond/ring/bokeh/core
    var themeName = "deep";     // 固定深空蓝
    var theme = THEMES[themeName];
    var palette = theme.palette; // 当前主题的记忆点 5 色（重要度 1→5）

    // ---------------- 尺寸 ----------------
    function measure() {
      var host = canvas.parentNode;
      if (!host) return;
      var rect = host.getBoundingClientRect();
      var newW = Math.max(240, Math.round(rect.width || 320));
      var newH = Math.max(240, Math.round(rect.height || 320));
      // 尺寸没变就不重建星空（切 tab / setData 时避免重复生成 1400 颗星）
      if (newW === viewW && newH === viewH && starCanvas) {
        dirty = true;
        return;
      }
      viewW = newW;
      viewH = newH;
      canvas.width = Math.round(viewW * dpr);
      canvas.height = Math.round(viewH * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      if (starCanvas) {
        // 拖动窗口大小时不要每帧重建 1400 颗星，等尺寸稳定后再重建
        window.clearTimeout(starRebuildTimer);
        starRebuildTimer = window.setTimeout(function () {
          if (!destroyed) { buildStarfield(); dirty = true; }
        }, 80);
      } else {
        buildStarfield();
      }
      dirty = true;
    }

    function onResize() {
      if (destroyed) return;
      measure();
    }

    // ---------------- 深空星空背景（离屏缓存，每帧只贴一次图） ----------------
    function buildStarfield() {
      var margin = 0.16;   // 四周留白，供视角视差平移
      var w = Math.max(320, Math.round(viewW * (1 + margin * 2)));
      var h = Math.max(320, Math.round(viewH * (1 + margin * 2)));
      var cv = document.createElement("canvas");
      cv.width = Math.round(w * dpr);
      cv.height = Math.round(h * dpr);
      var g = cv.getContext("2d");
      if (!g) { starCanvas = null; return; }
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      var rand = mulberry32(20261114 + w * 7 + h);

      // 底色：从深蓝黑到近黑
      var base = g.createLinearGradient(0, 0, 0, h);
      base.addColorStop(0, theme.bg[0]);
      base.addColorStop(0.55, theme.bg[1]);
      base.addColorStop(1, theme.bg[2]);
      g.fillStyle = base;
      g.fillRect(0, 0, w, h);

      // 星云：几团柔和的彩色光，拉出"深空"的层次
      var nebulas = theme.nebulas;
      for (var i = 0; i < nebulas.length; i++) {
        var nb = nebulas[i];
        var ncx = nb[0] * w, ncy = nb[1] * h, nr = nb[2] * Math.min(w, h);
        var grad = g.createRadialGradient(ncx, ncy, 0, ncx, ncy, nr);
        grad.addColorStop(0, "rgba(" + nb[3] + "," + nb[4] + ")");
        grad.addColorStop(0.55, "rgba(" + nb[3] + "," + (nb[4] * 0.35).toFixed(3) + ")");
        grad.addColorStop(1, "rgba(" + nb[3] + ",0)");
        g.fillStyle = grad;
        g.beginPath();
        g.arc(ncx, ncy, nr, 0, Math.PI * 2);
        g.fill();
      }

      // 银河带：斜向拉长的椭圆光带
      g.save();
      g.translate(w * 0.60, h * 0.42);
      g.rotate(-0.62);
      g.scale(2.1, 0.5);
      var bandR = Math.min(w, h) * 0.42;
      var band = g.createRadialGradient(0, 0, 0, 0, 0, bandR);
      band.addColorStop(0, "rgba(" + theme.band + ",0.14)");
      band.addColorStop(0.5, "rgba(" + theme.band + ",0.08)");
      band.addColorStop(1, "rgba(0,0,0,0)");
      g.fillStyle = band;
      g.beginPath();
      g.arc(0, 0, bandR, 0, Math.PI * 2);
      g.fill();
      g.restore();

      // 星系核心：中心一团很淡的蓝紫光，让画面更"宏伟"
      var coreGlow = g.createRadialGradient(w * 0.5, h * 0.47, 0,
                                            w * 0.5, h * 0.47, Math.min(w, h) * 0.55);
      coreGlow.addColorStop(0, "rgba(" + theme.core + ",0.14)");
      coreGlow.addColorStop(0.6, "rgba(" + theme.core + ",0.06)");
      coreGlow.addColorStop(1, "rgba(" + theme.core + ",0)");
      g.fillStyle = coreGlow;
      g.fillRect(0, 0, w, h);

      // 背景星：统一小而淡、不做十字星芒，避免被误认为可点击的"记忆星点"
      var count = Math.min(1400, Math.round((w * h) / 1100));
      for (var k = 0; k < count; k++) {
        var x = rand() * w, y = rand() * h;
        var r = rand() < 0.94 ? 0.28 + rand() * 0.62 : 0.85 + rand() * 0.65;
        var a = 0.26 + rand() * 0.60;
        var warm = rand();
        var col = warm < 0.06 ? theme.stars[0] : (warm < 0.45 ? theme.stars[1] : theme.stars[2]);
        if (r > 1.2) {
          var halo = g.createRadialGradient(x, y, 0, x, y, r * 5);
          halo.addColorStop(0, "rgba(" + col + ",0.32)");
          halo.addColorStop(1, "rgba(" + col + ",0)");
          g.fillStyle = halo;
          g.beginPath();
          g.arc(x, y, r * 5, 0, Math.PI * 2);
          g.fill();
        }
        g.fillStyle = "rgba(" + col + "," + a.toFixed(2) + ")";
        g.beginPath();
        g.arc(x, y, r, 0, Math.PI * 2);
        g.fill();
      }

      // 暗角：四角压暗，中心聚焦，更有纵深
      var vig = g.createRadialGradient(w / 2, h / 2, Math.min(w, h) * 0.2,
                                       w / 2, h / 2, Math.max(w, h) * 0.72);
      vig.addColorStop(0, "rgba(0,0,0,0)");
      vig.addColorStop(0.7, "rgba(0,0,0,0.25)");
      vig.addColorStop(1, "rgba(0,0,0,0.60)");
      g.fillStyle = vig;
      g.fillRect(0, 0, w, h);

      starCanvas = cv;
      starW = w;
      starH = h;
    }

    function drawBackground(sc) {
      ctx.fillStyle = theme.bg[0];
      ctx.fillRect(0, 0, viewW, viewH);
      if (sc && sc.stars && starCanvas) {
        var extraX = (starW - viewW) / 2;
        var extraY = (starH - viewH) / 2;
        // 拖动时星空轻微反向平移，强化"身处星空"的感觉（幅度刻意很小）
        var sx = clamp(-yaw * 16, -extraX * 0.85, extraX * 0.85);
        var sy = clamp(-pitch * 14, -extraY * 0.85, extraY * 0.85);
        ctx.drawImage(starCanvas, 0, 0, starCanvas.width, starCanvas.height,
                      -extraX + sx, -extraY + sy, starW, starH);
      } else {
        // 无星空形态：只留一层很淡的中心光 + 暗角，保持纵深
        var cg = ctx.createRadialGradient(viewW / 2, viewH / 2, 0,
                                          viewW / 2, viewH / 2, Math.min(viewW, viewH) * 0.7);
        cg.addColorStop(0, "rgba(" + theme.ambient + ",0.05)");
        cg.addColorStop(1, "rgba(" + theme.ambient + ",0)");
        ctx.fillStyle = cg;
        ctx.fillRect(0, 0, viewW, viewH);
        var vig = ctx.createRadialGradient(viewW / 2, viewH / 2, Math.min(viewW, viewH) * 0.2,
                                           viewW / 2, viewH / 2, Math.max(viewW, viewH) * 0.75);
        vig.addColorStop(0, "rgba(0,0,0,0)");
        vig.addColorStop(1, "rgba(0,0,0,0.55)");
        ctx.fillStyle = vig;
        ctx.fillRect(0, 0, viewW, viewH);
      }

      // 星群附近一层很淡的氛围光，让星座与星空过渡更自然
      var atm = ctx.createRadialGradient(viewW / 2, viewH / 2, 0,
                                          viewW / 2, viewH / 2, Math.min(viewW, viewH) * 0.62);
      atm.addColorStop(0, "rgba(" + theme.ambient + ",0.05)");
      atm.addColorStop(0.6, "rgba(" + theme.ambient + ",0.02)");
      atm.addColorStop(1, "rgba(" + theme.ambient + ",0)");
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      ctx.fillStyle = atm;
      ctx.fillRect(0, 0, viewW, viewH);
      ctx.restore();
    }

    // ---------------- 投影 ----------------
    function project(x, y, z) {
      var cy = Math.cos(yaw), sy = Math.sin(yaw);
      var cp = Math.cos(pitch), sp = Math.sin(pitch);
      var x1 = x * cy + z * sy;
      var z1 = -x * sy + z * cy;
      var y1 = y * cp - z1 * sp;
      var z2 = y * sp + z1 * cp;
      var persp = CAM_Z / (CAM_Z - z2 * CAM_Z_STRETCH);
      var scale = Math.min(viewW, viewH) * 0.34 * zoom;
      return {
        sx: viewW / 2 + panX + x1 * scale * persp,
        sy: viewH / 2 + panY + y1 * scale * persp,
        depth: z2,
        ps: persp * zoom
      };
    }

    // ---------------- 线框球体网格（极简/HUD 用） ----------------
    function drawSphereGrid() {
      ctx.save();
      ctx.lineWidth = 0.7;
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.10)";
      var R = 0.98;
      for (var li = -2; li <= 2; li++) {
        var lat = li * Math.PI / 7;
        var yy = Math.sin(lat) * R, rr = Math.cos(lat) * R;
        ctx.beginPath();
        for (var k = 0; k <= 64; k++) {
          var t = k / 64 * Math.PI * 2;
          var p = project(Math.cos(t) * rr, yy, Math.sin(t) * rr);
          if (k === 0) ctx.moveTo(p.sx, p.sy);
          else ctx.lineTo(p.sx, p.sy);
        }
        ctx.stroke();
      }
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.07)";
      for (var mi = 0; mi < 8; mi++) {
        var lon = mi * Math.PI / 8;
        ctx.beginPath();
        for (var k2 = 0; k2 <= 48; k2++) {
          var phi = -Math.PI / 2 + k2 / 48 * Math.PI;
          var p2 = project(Math.cos(phi) * Math.cos(lon) * R, Math.sin(phi) * R,
                           Math.cos(phi) * Math.sin(lon) * R);
          if (k2 === 0) ctx.moveTo(p2.sx, p2.sy);
          else ctx.lineTo(p2.sx, p2.sy);
        }
        ctx.stroke();
      }
      ctx.restore();
    }

    // ---------------- 邻接连线（星座形态） ----------------
    function drawLinks() {
      if (!linkPairs.length) return;
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      ctx.lineWidth = 0.8;
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.15)";
      ctx.beginPath();
      for (var i = 0; i < linkPairs.length; i++) {
        var a = nodes[linkPairs[i][0]];
        var b = nodes[linkPairs[i][1]];
        if (!a || !b) continue;
        var pa = project(a.x || 0, a.y || 0, a.z || 0);
        var pb = project(b.x || 0, b.y || 0, b.z || 0);
        ctx.moveTo(pa.sx, pa.sy);
        ctx.lineTo(pb.sx, pb.sy);
      }
      ctx.stroke();
      ctx.restore();
    }

    // ---------------- 全息 HUD 覆盖层 ----------------
    function drawHud() {
      var w = viewW, h = viewH;
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      // 扫描光带
      var scanY = h * 0.34;
      var sg = ctx.createLinearGradient(0, scanY - 30, 0, scanY + 30);
      sg.addColorStop(0, "rgba(" + theme.ring + ",0)");
      sg.addColorStop(0.5, "rgba(" + theme.ring + ",0.055)");
      sg.addColorStop(1, "rgba(" + theme.ring + ",0)");
      ctx.fillStyle = sg;
      ctx.fillRect(0, scanY - 30, w, 60);
      // 四角括号
      var L = 26, pad = 18;
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.35)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad, pad + L); ctx.lineTo(pad, pad); ctx.lineTo(pad + L, pad);
      ctx.moveTo(w - pad - L, pad); ctx.lineTo(w - pad, pad); ctx.lineTo(w - pad, pad + L);
      ctx.moveTo(pad, h - pad - L); ctx.lineTo(pad, h - pad); ctx.lineTo(pad + L, h - pad);
      ctx.moveTo(w - pad - L, h - pad); ctx.lineTo(w - pad, h - pad); ctx.lineTo(w - pad, h - pad - L);
      ctx.stroke();
      // 边缘刻度
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.16)";
      for (var x = 60; x < w - 30; x += 80) {
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, 6); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(x, h); ctx.lineTo(x, h - 6); ctx.stroke();
      }
      // 中心准星（对准底部头像）
      var c0 = project(0, 0, 0);
      var ccx = c0.sx, ccy = c0.sy;
      ctx.strokeStyle = "rgba(" + theme.ring + ",0.22)";
      ctx.beginPath();
      ctx.arc(ccx, ccy, 18, 0, Math.PI * 2);
      ctx.moveTo(ccx - 26, ccy); ctx.lineTo(ccx - 10, ccy);
      ctx.moveTo(ccx + 10, ccy); ctx.lineTo(ccx + 26, ccy);
      ctx.moveTo(ccx, ccy - 26); ctx.lineTo(ccx, ccy - 10);
      ctx.moveTo(ccx, ccy + 10); ctx.lineTo(ccx, ccy + 26);
      ctx.stroke();
      ctx.restore();
    }

    // ---------------- 静态层：参考环（经典样式） ----------------
    function drawRings(sc) {
      if (!sc || !sc.rings) return;
      if (sc.rings === "grid") { drawSphereGrid(); return; }
      ctx.save();
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 8]);
      for (var k = 0; k < RINGS.length; k++) {
        var ring = RINGS[k];
        ctx.beginPath();
        for (var i = 0; i < ring.length; i++) {
          var p = project(ring[i][0], ring[i][1], ring[i][2]);
          if (i === 0) ctx.moveTo(p.sx, p.sy);
          else ctx.lineTo(p.sx, p.sy);
        }
        ctx.strokeStyle = k === 0 ? "rgba(" + theme.ring + ",0.14)" : "rgba(" + theme.ring + ",0.07)";
        ctx.stroke();
      }
      ctx.restore();
    }

    // ---------------- 星 → 头像的柔和光束：加色混合 + 两遍描边（宽淡 + 窄亮） ----------------
    function drawRays() {
      if (!projected.length) return;
      var o = project(0, 0, 0);
      var cx = o.sx, cy = o.sy;
      var SEG = 10;
      var groups = [];
      for (var i = 0; i < projected.length; i++) {
        var p = projected[i];
        var n = p.node;
        var ci = clamp(Math.round(n.importance || 3), 1, 5) - 1;
        var dx = cx - p.sx, dy = cy - p.sy;
        if (dx * dx + dy * dy < 900) continue;   // 太靠近中心不画，避免中心糊成一团
        if (!groups[ci]) groups[ci] = [];
        for (var s = 0; s < SEG; s++) {
          if (!groups[ci][s]) groups[ci][s] = [];
          var t0 = s / SEG, t1 = (s + 1) / SEG;
          groups[ci][s].push([p.sx + dx * t0, p.sy + dy * t0,
                              p.sx + dx * t1, p.sy + dy * t1]);
        }
      }
      ctx.save();
      ctx.globalCompositeOperation = "lighter";   // 光叠加到背景上，而不是盖一层线
      ctx.lineCap = "round";
      var passes = [[3.2, 0.22], [1.0, 0.65]];     // 宽淡柔光 + 窄亮光芯（比之前更淡，避免生硬）
      for (var pi = 0; pi < passes.length; pi++) {
        ctx.lineWidth = passes[pi][0];
        var mul = passes[pi][1];
        for (var ci2 = 0; ci2 < groups.length; ci2++) {
          var segs = groups[ci2];
          if (!segs) continue;
          var rgb = hexToRgb(palette[ci2]);
          for (var s2 = 0; s2 < SEG; s2++) {
            var arr = segs[s2];
            if (!arr || !arr.length) continue;
            var fade = Math.pow(1 - (s2 + 0.5) / SEG, 2.4);
            var alpha = 0.26 * fade * mul;
            if (alpha < 0.008) continue;
            ctx.strokeStyle = "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + alpha.toFixed(3) + ")";
            ctx.beginPath();
            for (var k = 0; k < arr.length; k++) {
              var it = arr[k];
              ctx.moveTo(it[0], it[1]);
              ctx.lineTo(it[2], it[3]);
            }
            ctx.stroke();
          }
        }
      }
      ctx.restore();
    }

    // ---------------- 中心头像：小尺寸（约 7px 半径，可随 zoom 微调） ----------------
    function avatarRadius() {
      return clamp(Math.min(viewW, viewH) * 0.0165 * Math.sqrt(zoom), 4, 12);
    }

    function drawAvatar() {
      var p = project(0, 0, 0);
      var R = avatarRadius();
      var hue = theme.avatarHue != null ? theme.avatarHue : (avatar.hue || 220);
      var x = p.sx, y = p.sy;

      var halo = ctx.createRadialGradient(x, y, R * 0.25, x, y, R * 2.8);
      halo.addColorStop(0, "hsla(" + hue + ", 85%, 64%, 0.22)");
      halo.addColorStop(1, "hsla(" + hue + ", 85%, 58%, 0)");
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(x, y, R * 2.8, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      var g = ctx.createLinearGradient(x - R, y - R, x + R, y + R);
      g.addColorStop(0, "hsl(" + hue + ", 78%, 62%)");
      g.addColorStop(1, "hsl(" + ((hue + 46) % 360) + ", 72%, 48%)");
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(x, y, R, 0, Math.PI * 2);
      ctx.fill();
      ctx.lineWidth = Math.max(0.8, R * 0.09);
      ctx.strokeStyle = "rgba(255,255,255,0.32)";
      ctx.stroke();

      // 只有放大到一定程度才画首字母（保证小尺寸时干净）
      if (R >= 8 && avatar.text) {
        ctx.fillStyle = "#ffffff";
        ctx.font = "700 " + Math.round(R * 1.0) + "px 'Microsoft YaHei', -apple-system, 'Segoe UI', sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(avatar.text, x, y + R * 0.05);
      }
    }

    // ---------------- 星点贴图：6 种风格（页面可切换，方便挑一个） ----------------
    var STAR_STYLES = ["soft", "sparkle", "diamond", "ring", "bokeh", "core"];

    // 整体样式：改变画面的"形态构成"（背景、连线、网格、HUD、光斑），不是换颜色
    var SCENE_STYLES = {
      classic: { label: "经典星云", stars: true, rays: true, rings: true, links: false, hud: false, pointScale: 1 },
      constellation: { label: "星座连线", stars: true, rays: false, rings: false, links: true, hud: false, pointScale: 0.85 },
      minimal: { label: "极简线框", stars: false, rays: false, rings: "grid", links: false, hud: false, pointScale: 0.55 },
      hud: { label: "全息 HUD", stars: false, rays: false, rings: "grid", links: false, hud: true, pointScale: 0.65 },
      bokeh: { label: "光学散景", stars: true, rays: false, rings: false, links: false, hud: false, pointScale: 1.55, pointForce: "bokeh" }
    };
    var SCENE_ORDER = ["classic", "constellation", "minimal", "hud", "bokeh"];
    var sceneStyle = "classic";
    var linkPairs = [];
    var linksReady = false;      // 默认经典星云不画星座线，按需再算（省一次 O(n²)）

    function getSpriteSet(style) {
      if (spriteCache[style]) return spriteCache[style];
      var set = { normal: [], bright: [] };
      for (var ci = 0; ci < palette.length; ci++) {
        set.normal.push(makeStarSprite(style, palette[ci], false));
        set.bright.push(makeStarSprite(style, palette[ci], true));
      }
      spriteCache[style] = set;
      return set;
    }

    function makeStarSprite(style, hex, bright) {
      var rgb = hexToRgb(hex);
      var sz = 64, half = sz / 2;
      var cv = document.createElement("canvas");
      cv.width = sz;
      cv.height = sz;
      var g = cv.getContext("2d");
      var k = bright ? 1.18 : 0.94;

      function halo(radius, strength) {
        var gr = g.createRadialGradient(half, half, 0, half, half, radius);
        gr.addColorStop(0, "rgba(" + rgb + "," + (0.55 * strength).toFixed(2) + ")");
        gr.addColorStop(0.35, "rgba(" + rgb + "," + (0.16 * strength).toFixed(2) + ")");
        gr.addColorStop(0.72, "rgba(" + rgb + "," + (0.035 * strength).toFixed(2) + ")");
        gr.addColorStop(1, "rgba(" + rgb + ",0)");
        g.fillStyle = gr;
        g.beginPath();
        g.arc(half, half, radius, 0, Math.PI * 2);
        g.fill();
      }
      function ray(angle, length, alpha, width) {
        var x2 = half + Math.cos(angle) * half * length;
        var y2 = half + Math.sin(angle) * half * length;
        var gr = g.createLinearGradient(half, half, x2, y2);
        gr.addColorStop(0, "rgba(255,255,255," + Math.min(1, alpha * 1.15).toFixed(2) + ")");
        gr.addColorStop(0.25, "rgba(255,255,255," + (alpha * 0.5).toFixed(2) + ")");
        gr.addColorStop(1, "rgba(255,255,255,0)");
        g.strokeStyle = gr;
        g.lineWidth = width;
        g.lineCap = "round";
        g.beginPath();
        g.moveTo(half, half);
        g.lineTo(x2, y2);
        g.stroke();
      }
      function whiteCore(radius, a0, a1) {
        var core = g.createRadialGradient(half, half, 0, half, half, radius);
        core.addColorStop(0, "rgba(255,255,255," + a0 + ")");
        core.addColorStop(0.42, "rgba(255,255,255," + a1 + ")");
        core.addColorStop(0.78, "rgba(" + rgb + ",0.55)");
        core.addColorStop(1, "rgba(" + rgb + ",0)");
        g.fillStyle = core;
        g.beginPath();
        g.arc(half, half, radius, 0, Math.PI * 2);
        g.fill();
      }

      if (style === "soft") {
        halo(half, 1.0 * k);
        var len = bright ? 0.90 : 0.70;
        var a = (bright ? 0.58 : 0.34) * k;
        ray(0, len, a, 2.6);
        ray(Math.PI, len, a, 2.6);
        ray(Math.PI / 2, len, a, 2.6);
        ray(-Math.PI / 2, len, a, 2.6);
        for (var i = 1; i <= 7; i += 2) ray(Math.PI / 4 * i, len * 0.62, a * 0.4, 2.0);
        whiteCore(half * (bright ? 0.30 : 0.26), "0.98", "0.90");
      } else if (style === "sparkle") {
        halo(half * 0.72, 0.75 * k);
        var len2 = bright ? 1.05 : 0.85;
        var a2 = (bright ? 0.90 : 0.55) * k;
        ray(0, len2, a2, 1.6);
        ray(Math.PI, len2, a2, 1.6);
        ray(Math.PI / 2, len2, a2, 1.6);
        ray(-Math.PI / 2, len2, a2, 1.6);
        for (var j = 1; j <= 7; j += 2) ray(Math.PI / 4 * j, len2 * 0.7, a2 * 0.55, 1.2);
        whiteCore(half * 0.18, "1", "0.95");
      } else if (style === "diamond") {
        halo(half * 0.95, 0.85 * k);
        var outer = half * (bright ? 0.98 : 0.80);
        var inner = outer * 0.20;
        var pts = [];
        for (var p = 0; p < 8; p++) {
          var ang = -Math.PI / 2 + p * Math.PI / 4;
          var rr = (p % 2 === 0) ? outer : inner;
          pts.push([half + Math.cos(ang) * rr, half + Math.sin(ang) * rr]);
        }
        var dg = g.createRadialGradient(half, half, 0, half, half, outer);
        dg.addColorStop(0, "rgba(255,255,255,0.98)");
        dg.addColorStop(0.25, "rgba(255,255,255,0.75)");
        dg.addColorStop(0.55, "rgba(" + rgb + ",0.55)");
        dg.addColorStop(1, "rgba(" + rgb + ",0)");
        g.fillStyle = dg;
        g.beginPath();
        g.moveTo(pts[0][0], pts[0][1]);
        for (var qi = 1; qi < pts.length; qi++) g.lineTo(pts[qi][0], pts[qi][1]);
        g.closePath();
        g.fill();
        whiteCore(half * 0.16, "1", "0.92");
      } else if (style === "ring") {
        halo(half * 0.92, 0.80 * k);
        var ringR = half * (bright ? 0.56 : 0.50);
        var ringW = half * (bright ? 0.13 : 0.11);
        g.strokeStyle = "rgba(" + rgb + ",0.20)";
        g.lineWidth = ringW * 2.2;
        g.beginPath();
        g.arc(half, half, ringR, 0, Math.PI * 2);
        g.stroke();
        var rg = g.createLinearGradient(half - ringR, half - ringR, half + ringR, half + ringR);
        rg.addColorStop(0, "rgba(255,255,255,0.95)");
        rg.addColorStop(0.5, "rgba(" + rgb + ",0.95)");
        rg.addColorStop(1, "rgba(" + rgb + ",0.35)");
        g.strokeStyle = rg;
        g.lineWidth = ringW;
        g.beginPath();
        g.arc(half, half, ringR, 0, Math.PI * 2);
        g.stroke();
        whiteCore(half * 0.12, "0.9", "0.6");
      } else if (style === "bokeh") {
        var bg = g.createRadialGradient(half, half, 0, half, half, half * 0.98);
        bg.addColorStop(0, "rgba(" + rgb + ",0.10)");
        bg.addColorStop(0.55, "rgba(" + rgb + ",0.16)");
        bg.addColorStop(0.82, "rgba(" + rgb + ",0.30)");
        bg.addColorStop(1, "rgba(" + rgb + ",0)");
        g.fillStyle = bg;
        g.beginPath();
        g.arc(half, half, half * 0.98, 0, Math.PI * 2);
        g.fill();
        g.fillStyle = "rgba(255,255,255,0.18)";
        g.beginPath();
        g.arc(half, half, half * 0.12, 0, Math.PI * 2);
        g.fill();
      } else {
        halo(half * 0.62, 1.2 * k);
        whiteCore(half * (bright ? 0.42 : 0.34), "1", "0.95");
        var a3 = 0.28 * k;
        ray(0, 0.45, a3, 1.6);
        ray(Math.PI, 0.45, a3, 1.6);
        ray(Math.PI / 2, 0.45, a3, 1.6);
        ray(-Math.PI / 2, 0.45, a3, 1.6);
      }
      return cv;
    }

    // ---------------- 节点：发光星点，按透明度档 × 颜色批量贴图 ----------------
    function drawNodes(sc) {
      sc = sc || SCENE_STYLES[sceneStyle] || SCENE_STYLES.classic;
      var pointStyle = sc.pointForce || starStyle;
      var set = getSpriteSet(pointStyle);
      var pointScale = sc.pointScale || 1;
      // batches[bucket][colorIdx] = [ [sx,sy,size], ... ]
      var batches = null;
      for (var i = 0; i < projected.length; i++) {
        var p = projected[i];
        var n = p.node;
        var imp = clamp(Math.round(n.importance || 3), 1, 5);
        var near = clamp((p.depth + 1) / 2, 0, 1);
        var bright = clamp(n.brightness || 0.6, 0, 1);
        var alpha = (0.18 + 0.72 * near) * (0.55 + 0.45 * bright);
        var bucket = clamp(Math.round(alpha * 3), 0, 3);
        var size = clamp((13 + (n.size || 1) * 15) * (0.55 + 0.45 * p.ps), 12, 70) * pointScale;
        if (!batches) batches = [];
        if (!batches[bucket]) batches[bucket] = [[], [], [], [], []];
        batches[bucket][imp - 1].push([p.sx, p.sy, size]);
      }
      if (!batches) return;

      ctx.save();
      ctx.globalCompositeOperation = "lighter";   // 星点作为"光"叠加到星空上，边缘更柔和
      // 透明度档从低到高 → 保证近处光点压住远处的
      for (var b = 0; b < batches.length; b++) {
        if (!batches[b]) continue;
        ctx.globalAlpha = ALPHA_LEVELS[b];
        for (var ci = 0; ci < 5; ci++) {
          var list = batches[b][ci];
          if (!list.length) continue;
          var img = ci >= 3 ? set.bright[ci] : set.normal[ci];
          for (var j = 0; j < list.length; j++) {
            var it = list[j];
            ctx.drawImage(img, it[0] - it[2] / 2, it[1] - it[2] / 2, it[2], it[2]);
          }
        }
      }
      ctx.restore();
    }

    function drawHighlights() {
      if (!hoveredId && !selectedId) return;
      for (var i = 0; i < projected.length; i++) {
        var p = projected[i];
        var n = p.node;
        var isHover = n.id === hoveredId;
        var isSel = n.id === selectedId;
        if (!isHover && !isSel) continue;
        var size = clamp((13 + (n.size || 1) * 15) * (0.55 + 0.45 * p.ps), 12, 70) *
          ((SCENE_STYLES[sceneStyle] || SCENE_STYLES.classic).pointScale || 1);
        var coreR = Math.max(2, size * 0.12);
        ctx.strokeStyle = "rgba(255,255,255,0.95)";
        ctx.lineWidth = isSel ? 2 : 1.4;
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, coreR + 5, 0, Math.PI * 2);
        ctx.stroke();
        if (isSel) {
          ctx.fillStyle = "rgba(255,255,255,0.92)";
          ctx.font = "600 11px 'Microsoft YaHei', -apple-system, 'Segoe UI', sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "bottom";
          ctx.fillText((n.text || "").slice(0, 22), p.sx, p.sy - coreR - 9);
        }
      }
    }

    function draw() {
      if (destroyed) return;
      var sc = SCENE_STYLES[sceneStyle] || SCENE_STYLES.classic;
      drawBackground(sc);
      drawRings(sc);

      projected = [];
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        var q = project(n.x || 0, n.y || 0, n.z || 0);
        projected.push({ node: n, sx: q.sx, sy: q.sy, depth: q.depth, ps: q.ps });
      }
      projected.sort(function (a, b) { return a.depth - b.depth; });

      if (nodes.length) {
        if (sc.links) {
          if (!linksReady) { computeLinks(); linksReady = true; }
          drawLinks();
        }
        if (sc.rays) drawRays();
        drawNodes(sc);
      }
      drawAvatar();
      drawHighlights();
      if (sc.hud) drawHud();

      if (!nodes.length) {
        ctx.fillStyle = "rgba(190,205,225,0.6)";
        ctx.font = "13px 'Microsoft YaHei', -apple-system, 'Segoe UI', sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("暂无总结记忆", viewW / 2, viewH - 28);
      }
    }

    // ---------------- 交互 ----------------
    function localPoint(ev) {
      var rect = canvas.getBoundingClientRect();
      return { x: ev.clientX - rect.left, y: ev.clientY - rect.top };
    }

    function pick(pt) {
      var best = null, bestDist = Infinity;
      for (var i = 0; i < projected.length; i++) {
        var p = projected[i];
        var dx = pt.x - p.sx, dy = pt.y - p.sy;
        var d = Math.sqrt(dx * dx + dy * dy);
        var limit = Math.max(10, 4 + 11 * (p.ps || 1));
        if (d <= limit && d < bestDist) { best = p; bestDist = d; }
      }
      return best;
    }

    function emitHover(node, pt) {
      if (!opts.onHover) return;
      if (!node) { opts.onHover(null, null); return; }
      opts.onHover(node.node, pt);
    }

    function onPointerDown(ev) {
      if (ev.button !== undefined && ev.button !== 0) return;
      var pt0 = localPoint(ev);
      var av0 = project(0, 0, 0);
      var onAvatar = Math.sqrt((pt0.x - av0.sx) * (pt0.x - av0.sx) +
                               (pt0.y - av0.sy) * (pt0.y - av0.sy)) <= avatarRadius() + 12;
      dragMode = onAvatar ? "pan" : "rotate";
      dragging = true;
      dragMoved = 0;
      velYaw = 0;
      velPitch = 0;
      canvas.style.cursor = "grabbing";
      lastX = ev.clientX;
      lastY = ev.clientY;
      canvas.classList.add("dragging");
      try { canvas.setPointerCapture(ev.pointerId); } catch (e) {}
    }

    function onPointerMove(ev) {
      if (dragging) {
        var dx = ev.clientX - lastX;
        var dy = ev.clientY - lastY;
        lastX = ev.clientX;
        lastY = ev.clientY;
        dragMoved += Math.abs(dx) + Math.abs(dy);
        if (dragMode === "pan") {
          // 拖动头像：整个世界一起平移（限制在画布内，避免拖丢）
          panX = clamp(panX + dx, -viewW * 0.45, viewW * 0.45);
          panY = clamp(panY + dy, -viewH * 0.45, viewH * 0.45);
          dirty = true;
          return;
        }
        var dyaw = dx * 0.0062;
        var dpitch = -dy * 0.0062;
        yaw += dyaw;
        pitch = clamp(pitch + dpitch, -1.28, 1.28);
        velYaw = dyaw;
        velPitch = dpitch;
        hoveredId = null;
        dirty = true;                    // 只标脏，由 rAF 统一画
        return;
      }
      var pt = localPoint(ev);
      var av = project(0, 0, 0);
      var overAvatar = Math.sqrt((pt.x - av.sx) * (pt.x - av.sx) +
                                 (pt.y - av.sy) * (pt.y - av.sy)) <= avatarRadius() + 12;
      if (overAvatar) {
        canvas.style.cursor = "grab";
        if (hoveredId) { hoveredId = null; dirty = true; }
        emitHover(null, null);
        return;
      }
      var hit = pick(pt);
      // 光标提示：只有真正的记忆星点才显示"可点击"手型，背景星星不算
      canvas.style.cursor = hit ? "pointer" : "grab";
      var newId = hit ? hit.node.id : null;
      if (newId !== hoveredId) {
        hoveredId = newId;
        dirty = true;
      }
      emitHover(hit, pt);
    }

    function onPointerUp(ev) {
      if (!dragging) return;
      var wasClick = dragMoved < 5;
      var wasPan = dragMode === "pan";
      dragging = false;
      dragMode = null;
      canvas.classList.remove("dragging");
      canvas.style.cursor = "grab";
      try { canvas.releasePointerCapture(ev.pointerId); } catch (e) {}
      if (wasClick && !wasPan) {
        var pt = localPoint(ev);
        var hit = pick(pt);
        if (hit && opts.onSelect) {
          selectedId = hit.node.id;
          opts.onSelect(hit.node);
        }
      }
      dirty = true;
    }

    function onPointerLeave() {
      if (dragging) return;
      canvas.style.cursor = "grab";
      if (hoveredId) { hoveredId = null; dirty = true; }
      emitHover(null, null);
    }

    function onWheel(ev) {
      ev.preventDefault();
      var factor = Math.exp(-ev.deltaY * 0.0016);
      zoom = clamp(zoom * factor, MIN_ZOOM, MAX_ZOOM);
      dirty = true;
    }

    function onDblClick() { resetView(); }

    // ---------------- 生命周期 ----------------
    function loop() {
      if (destroyed) return;
      if (!dragging) {
        if (Math.abs(velYaw) > MIN_VEL || Math.abs(velPitch) > MIN_VEL) {
          yaw += velYaw;
          pitch = clamp(pitch + velPitch, -1.28, 1.28);
          velYaw *= INERTIA_DAMP;
          velPitch *= INERTIA_DAMP;
          if (Math.abs(velYaw) < MIN_VEL) velYaw = 0;
          if (Math.abs(velPitch) < MIN_VEL) velPitch = 0;
          dirty = true;
        }
        if (autoRotate) {
          yaw += AUTO_SPEED;
          dirty = true;
        }
      }
      if (dirty) {
        dirty = false;
        draw();
      }
      raf = window.requestAnimationFrame(loop);
    }

    function resetView() {
      yaw = -0.6;
      pitch = -0.28;
      zoom = 1.2;
      panX = 0;
      panY = 0;
      velYaw = 0;
      velPitch = 0;
      dirty = true;
    }

    function setAutoRotate(on) {
      autoRotate = !!on;
      dirty = true;
      return autoRotate;
    }

    function toggleAutoRotate() { return setAutoRotate(!autoRotate); }

    function zoomBy(factor) {
      zoom = clamp(zoom * (factor || 1.2), MIN_ZOOM, MAX_ZOOM);
      dirty = true;
      return zoom;
    }

    // ---------------- 邻接关系（星座连线用） ----------------
    function addLink(i, j, seen, cap) {
      if (j < 0 || linkPairs.length >= cap) return;
      var key = i < j ? i + "_" + j : j + "_" + i;
      if (seen[key]) return;
      seen[key] = 1;
      linkPairs.push([i, j]);
    }

    function computeLinks() {
      linkPairs = [];
      var n = nodes.length;
      if (n < 2) return;
      var limit = Math.min(n, 520);
      var cap = Math.min(900, n * 2);
      var seen = {};
      for (var i = 0; i < limit && linkPairs.length < cap; i++) {
        var a = nodes[i];
        var j1 = -1, j2 = -1, d1 = Infinity, d2 = Infinity;
        for (var j = 0; j < limit; j++) {
          if (j === i) continue;
          var b = nodes[j];
          var dx = (a.x || 0) - (b.x || 0);
          var dy = (a.y || 0) - (b.y || 0);
          var dz = (a.z || 0) - (b.z || 0);
          var dd = dx * dx + dy * dy + dz * dz;
          if (dd < d1) { d2 = d1; j2 = j1; d1 = dd; j1 = j; }
          else if (dd < d2) { d2 = dd; j2 = j; }
        }
        addLink(i, j1, seen, cap);
        addLink(i, j2, seen, cap);
      }
    }

    function setData(data) {
      data = data || {};
      nodes = (data.nodes || []).filter(function (n) {
        return n && typeof n.x === "number" && typeof n.y === "number" && typeof n.z === "number";
      });
      avatar = data.avatar || { text: "记", hue: 220 };
      hoveredId = null;
      selectedId = null;
      panX = 0;
      panY = 0;
      linksReady = false;
      measure();
      dirty = true;
      return nodes.length;
    }

    function destroy() {
      destroyed = true;
      if (raf) { window.cancelAnimationFrame(raf); raf = 0; }
      window.clearTimeout(starRebuildTimer);
      if (resizeObs) { try { resizeObs.disconnect(); } catch (e) {} resizeObs = null; }
      window.removeEventListener("resize", onResize);
      canvas.removeEventListener("pointerdown", onPointerDown);
      canvas.removeEventListener("pointermove", onPointerMove);
      canvas.removeEventListener("pointerup", onPointerUp);
      canvas.removeEventListener("pointerleave", onPointerLeave);
      canvas.removeEventListener("wheel", onWheel);
      canvas.removeEventListener("dblclick", onDblClick);
      var host = canvas.parentNode;
      if (host) { try { host.removeChild(canvas); } catch (e) {} }
    }

    // ---------------- 绑定 ----------------
    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerUp);
    canvas.addEventListener("pointerleave", onPointerLeave);
    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("dblclick", onDblClick);

    if (window.ResizeObserver) {
      try {
        resizeObs = new ResizeObserver(function () {
          if (destroyed) return;
          window.cancelAnimationFrame(resizeTimer);
          resizeTimer = window.requestAnimationFrame(onResize);
        });
        if (canvas.parentNode) resizeObs.observe(canvas.parentNode);
      } catch (e) { resizeObs = null; }
    }
    window.addEventListener("resize", onResize);

    measure();
    raf = window.requestAnimationFrame(loop);

    return {
      setData: setData,
      destroy: destroy,
      setAutoRotate: setAutoRotate,
      toggleAutoRotate: toggleAutoRotate,
      zoomBy: zoomBy,
      resetView: resetView,
      setStarStyle: function (name) {
        if (STAR_STYLES.indexOf(name) >= 0 && name !== starStyle) {
          starStyle = name;
          dirty = true;
        }
        return starStyle;
      },
      getStarStyle: function () { return starStyle; },
      setTheme: function (name) {
        if (!THEMES[name] || name === themeName) return themeName;
        themeName = name;
        theme = THEMES[name];
        palette = theme.palette;
        spriteCache = {};            // 记忆点配色随主题变化，旧贴图作废
        buildStarfield();
        dirty = true;
        return themeName;
      },
      getTheme: function () { return themeName; },
      getPalette: function () { return palette.slice(); },
      setSceneStyle: function (name) {
        if (!SCENE_STYLES[name] || name === sceneStyle) return sceneStyle;
        sceneStyle = name;
        dirty = true;
        return sceneStyle;
      },
      getSceneStyle: function () { return sceneStyle; },
      getAutoRotate: function () { return autoRotate; },
      // 仅供 Node 端测试使用：投影 / 拾取 / 当前视图状态
      _debug: function () {
        return {
          state: function () {
            return {
              viewW: viewW, viewH: viewH, yaw: yaw, pitch: pitch, zoom: zoom,
              panX: panX, panY: panY, autoRotate: autoRotate
            };
          },
          project: function (x, y, z) { return project(x || 0, y || 0, z || 0); },
          pick: function (x, y) { return pick({ x: x, y: y }); },
          draw: function () { draw(); },
          avatarRadius: avatarRadius,
          reset: resetView
        };
      }
    };
  }

  window.MemoryStarMap = { create: create };
})();
