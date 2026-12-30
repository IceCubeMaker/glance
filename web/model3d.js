"use strict";
// 3D model preview for glance: parse common mesh formats and render a small shaded picture (no deps).
// Used by map.js when a model file tile is zoomed in far enough. Loaded as a plain script (no modules).
(function () {
  const TAU = Math.PI * 2;

  function textFromBytes(buf, start, end) {
    const u = new Uint8Array(buf, start || 0, (end == null ? buf.byteLength : end) - (start || 0));
    if (u.length > 1 << 20) { // decode in chunks to avoid call stack / arg limits
      let s = "", i = 0;
      for (; i < u.length; i += 8192) s += String.fromCharCode.apply(null, u.subarray(i, i + 8192));
      return s;
    }
    return String.fromCharCode.apply(null, u);
  }

  function hexRGB(hex) {
    const h = String(hex || "#d8c2bd").replace("#", "");
    const v = h.length === 3 ? h.split("").map(x => x + x).join("") : h;
    const n = parseInt(v.length === 6 ? v : "d8c2bd", 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  function bboxOf(pos) {
    const min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
    for (let i = 0; i < pos.length; i += 3) {
      const x = pos[i], y = pos[i + 1], z = pos[i + 2];
      if (x < min[0]) min[0] = x; if (x > max[0]) max[0] = x;
      if (y < min[1]) min[1] = y; if (y > max[1]) max[1] = y;
      if (z < min[2]) min[2] = z; if (z > max[2]) max[2] = z;
    }
    if (!isFinite(min[0])) { min[0] = min[1] = min[2] = 0; max[0] = max[1] = max[2] = 0; }
    return { min: min, max: max };
  }

  function capTriangles(pos, idx, maxTris) {
    const tri = (idx.length / 3) | 0;
    if (tri <= maxTris) return { pos: pos, idx: idx, tri: tri };
    const step = Math.ceil(tri / maxTris);
    const out = [];
    for (let t = 0, kept = 0; t < tri && kept < maxTris; t += step, kept++) {
      const o = t * 3;
      out.push(idx[o], idx[o + 1], idx[o + 2]);
    }
    return { pos: pos, idx: new Uint32Array(out), tri: (out.length / 3) | 0 };
  }

  function meshFromIndexed(positions, indices) {
    if (!positions || !indices || positions.length < 9 || indices.length < 3) return null;
    let capped = capTriangles(positions, indices, 200000);
    // drop degenerate/out-of-range indices
    const vcount = (capped.pos.length / 3) | 0;
    const clean = [];
    for (let i = 0; i + 2 < capped.idx.length; i += 3) {
      const a = capped.idx[i], b = capped.idx[i + 1], c = capped.idx[i + 2];
      if (a >= 0 && b >= 0 && c >= 0 && a < vcount && b < vcount && c < vcount) clean.push(a, b, c);
    }
    if (clean.length < 3) return null;
    const idx = new Uint32Array(clean);
    return { positions: positions, indices: idx, triangles: (idx.length / 3) | 0, bbox: bboxOf(positions) };
  }

  function meshFromPositions(positions, triCount) {
    const n = (triCount * 9) | 0;
    if (n < 9) return null;
    const idx = new Uint32Array(triCount * 3);
    for (let i = 0; i < triCount * 3; i++) idx[i] = i;
    return meshFromIndexed(positions.slice(0, n), idx);
  }

  function extOf(name) {
    const m = String(name || "").toLowerCase().match(/\.([a-z0-9]+)$/);
    return m ? m[1] : "";
  }

  // ---- STL (binary + ascii) ----
  function parseSTL(buf) {
    if (buf.byteLength < 84) return parseSTLAscii(textFromBytes(buf));
    const dv = new DataView(buf);
    const triCount = dv.getUint32(80, true);
    const binarySize = 84 + triCount * 50;
    const head = textFromBytes(buf, 0, 5).toLowerCase();
    const looksAscii = head === "solid" && buf.byteLength !== binarySize;
    if (looksAscii) {
      const txt = textFromBytes(buf);
      if (/facet\s+normal/i.test(txt) && /vertex/i.test(txt)) return parseSTLAscii(txt);
    }
    // binary path (also fall back if ascii detection was wrong but binary fits)
    const count = (buf.byteLength - 84) >= 0 ? Math.min(triCount, Math.floor((buf.byteLength - 84) / 50)) : 0;
    if (count <= 0) return parseSTLAscii(textFromBytes(buf));
    const pos = new Float32Array(count * 9);
    let o = 84, p = 0;
    for (let i = 0; i < count; i++) {
      if (o + 50 > buf.byteLength) break;
      o += 12; // normal
      for (let v = 0; v < 3; v++) {
        pos[p++] = dv.getFloat32(o, true); o += 4;
        pos[p++] = dv.getFloat32(o, true); o += 4;
        pos[p++] = dv.getFloat32(o, true); o += 4;
      }
      o += 2; // attribute byte count
    }
    return meshFromPositions(pos, (p / 9) | 0);
  }

  function parseSTLAscii(text) {
    const pos = [];
    const re = /vertex\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)/g;
    let m;
    while ((m = re.exec(text))) {
      pos.push(parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3]));
    }
    const tri = Math.floor(pos.length / 9);
    if (tri <= 0) return null;
    return meshFromPositions(new Float32Array(pos.slice(0, tri * 9)), tri);
  }

  // ---- OBJ ----
  function parseOBJ(text) {
    const verts = []; // xyz flat
    const idx = [];
    const lines = String(text).split(/\r?\n/);
    for (let li = 0; li < lines.length; li++) {
      const line = lines[li].trim();
      if (!line || line.charAt(0) === "#") continue;
      if (line.startsWith("v ")) {
        const p = line.split(/\s+/);
        if (p.length >= 4) verts.push(parseFloat(p[1]), parseFloat(p[2]), parseFloat(p[3]));
      } else if (line.startsWith("f ")) {
        const p = line.trim().split(/\s+/).slice(1);
        const face = [];
        for (let i = 0; i < p.length; i++) {
          const tok = p[i].split("/")[0];
          if (!tok) continue;
          let vi = parseInt(tok, 10);
          if (!isFinite(vi) || vi === 0) continue;
          const n = (verts.length / 3) | 0;
          if (vi < 0) vi = n + vi + 1; // -1 => last
          face.push(vi - 1); // 1-based to 0-based
        }
        for (let i = 1; i + 1 < face.length; i++) {
          idx.push(face[0], face[i], face[i + 1]);
        }
      }
    }
    return meshFromIndexed(new Float32Array(verts), new Uint32Array(idx));
  }

  // ---- PLY (ascii + binary_little_endian) ----
  function plyTypeSize(type) {
    switch (type) {
      case "char": case "int8": case "uchar": case "uint8": return 1;
      case "short": case "int16": case "ushort": case "uint16": return 2;
      case "int": case "int32": case "uint": case "uint32": case "float": case "float32": return 4;
      case "double": case "float64": return 8;
      default: return 0;
    }
  }

  function plyReadNumber(dv, off, type) {
    switch (type) {
      case "char": case "int8": return dv.getInt8(off);
      case "uchar": case "uint8": return dv.getUint8(off);
      case "short": case "int16": return dv.getInt16(off, true);
      case "ushort": case "uint16": return dv.getUint16(off, true);
      case "int": case "int32": return dv.getInt32(off, true);
      case "uint": case "uint32": return dv.getUint32(off, true);
      case "float": case "float32": return dv.getFloat32(off, true);
      case "double": case "float64": return dv.getFloat64(off, true);
      default: return 0;
    }
  }

  function parsePLY(buf) {
    const u = new Uint8Array(buf);
    // find header end ("end_header\n" or \r\n)
    let headerEnd = -1;
    for (let i = 0; i < Math.min(u.length - 10, 500000); i++) {
      if (u[i] === 101 && u[i + 1] === 110 && u[i + 2] === 100 && u[i + 3] === 95 &&
          u[i + 4] === 104 && u[i + 5] === 101 && u[i + 6] === 97 && u[i + 7] === 100 &&
          u[i + 8] === 101 && u[i + 9] === 114) { // "end_header"
        let j = i + 10;
        if (u[j] === 13) j++;
        if (u[j] === 10) j++;
        headerEnd = j;
        break;
      }
    }
    if (headerEnd < 0) return null;
    const header = textFromBytes(buf, 0, headerEnd);
    const lines = header.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    const formatLine = lines.find(l => l.startsWith("format ")) || "format ascii 1.0";
    const format = formatLine.split(/\s+/)[1] || "ascii";

    const elements = [];
    let cur = null;
    for (let i = 0; i < lines.length; i++) {
      const parts = lines[i].split(/\s+/);
      if (parts[0] === "element") {
        cur = { name: parts[1], count: parseInt(parts[2], 10) || 0, props: [] };
        elements.push(cur);
      } else if (parts[0] === "property" && cur) {
        if (parts[1] === "list") {
          cur.props.push({ list: true, countType: parts[2], itemType: parts[3], name: parts[4] });
        } else {
          cur.props.push({ list: false, type: parts[1], name: parts[2] });
        }
      }
    }

    if (format === "ascii") return parsePLYAscii(textFromBytes(buf, headerEnd), elements);
    if (format === "binary_little_endian") return parsePLYBinary(buf, headerEnd, elements);
    return null; // binary_big_endian not required
  }

  function parsePLYAscii(text, elements) {
    const tokens = String(text).trim().split(/\s+/);
    let ti = 0;
    const verts = [];
    const faces = [];
    for (let ei = 0; ei < elements.length; ei++) {
      const el = elements[ei];
      for (let n = 0; n < el.count; n++) {
        if (el.name === "vertex") {
          let x = 0, y = 0, z = 0;
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = parseInt(tokens[ti++], 10) || 0;
              for (let k = 0; k < count; k++) ti++;
            } else {
              const v = parseFloat(tokens[ti++]);
              if (p.name === "x") x = v; else if (p.name === "y") y = v; else if (p.name === "z") z = v;
            }
          }
          verts.push(x, y, z);
        } else if (el.name === "face") {
          let face = null;
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = parseInt(tokens[ti++], 10) || 0;
              const arr = [];
              for (let k = 0; k < count; k++) arr.push(parseInt(tokens[ti++], 10));
              if (!face && (p.name === "vertex_indices" || p.name === "vertex_index")) face = arr;
              if (!face) face = arr; // first list on face
            } else {
              ti++;
            }
          }
          if (face && face.length >= 3) faces.push(face);
        } else {
          // skip unknown element
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = parseInt(tokens[ti++], 10) || 0;
              for (let k = 0; k < count; k++) ti++;
            } else {
              ti++;
            }
          }
        }
        if (ti > tokens.length) break;
      }
    }
    const idx = [];
    for (let fi = 0; fi < faces.length; fi++) {
      const f = faces[fi];
      for (let i = 1; i + 1 < f.length; i++) idx.push(f[0], f[i], f[i + 1]);
    }
    return meshFromIndexed(new Float32Array(verts), new Uint32Array(idx));
  }

  function parsePLYBinary(buf, offset, elements) {
    const dv = new DataView(buf);
    let o = offset;
    const verts = [];
    const idx = [];
    for (let ei = 0; ei < elements.length; ei++) {
      const el = elements[ei];
      for (let n = 0; n < el.count; n++) {
        if (o >= buf.byteLength) break;
        if (el.name === "vertex") {
          let x = 0, y = 0, z = 0;
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = plyReadNumber(dv, o, p.countType); o += plyTypeSize(p.countType);
              const isz = plyTypeSize(p.itemType);
              for (let k = 0; k < count; k++) { /* skip */ o += isz; }
            } else {
              const v = plyReadNumber(dv, o, p.type);
              o += plyTypeSize(p.type);
              if (p.name === "x") x = v; else if (p.name === "y") y = v; else if (p.name === "z") z = v;
            }
          }
          verts.push(x, y, z);
        } else if (el.name === "face") {
          let face = null;
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = plyReadNumber(dv, o, p.countType); o += plyTypeSize(p.countType);
              const arr = [];
              for (let k = 0; k < count; k++) { arr.push(plyReadNumber(dv, o, p.itemType)); o += plyTypeSize(p.itemType); }
              if (!face && (p.name === "vertex_indices" || p.name === "vertex_index")) face = arr;
              if (!face) face = arr;
            } else {
              o += plyTypeSize(p.type);
            }
          }
          if (face && face.length >= 3) {
            for (let i = 1; i + 1 < face.length; i++) idx.push(face[0], face[i], face[i + 1]);
          }
        } else {
          // skip unknown element by property sizes
          for (let pi = 0; pi < el.props.length; pi++) {
            const p = el.props[pi];
            if (p.list) {
              const count = plyReadNumber(dv, o, p.countType); o += plyTypeSize(p.countType);
              o += count * plyTypeSize(p.itemType);
            } else {
              o += plyTypeSize(p.type);
            }
          }
        }
      }
    }
    return meshFromIndexed(new Float32Array(verts), new Uint32Array(idx));
  }

  // ---- glTF / GLB ----
  function readAccessor(gltf, bin, accessorIndex) {
    const acc = gltf.accessors && gltf.accessors[accessorIndex];
    if (!acc) return null;
    const view = gltf.bufferViews && gltf.bufferViews[acc.bufferView];
    if (!view) return null;
    const buffer = bin;
    const off = (view.byteOffset || 0) + (acc.byteOffset || 0);
    const compCount = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4, MAT4: 16 }[acc.type] || 1;
    const stride = view.byteStride || (compCount * compSize(acc.componentType));
    const out = [];
    for (let i = 0; i < acc.count; i++) {
      const base = off + i * stride;
      for (let c = 0; c < compCount; c++) out.push(readComponent(buffer, base + c * compSize(acc.componentType), acc.componentType));
    }
    return { data: out, count: acc.count, compCount: compCount, type: acc.type };
  }

  function compSize(ct) {
    switch (ct) {
      case 5120: case 5121: return 1; // byte/ubyte
      case 5122: case 5123: return 2; // short/ushort
      case 5125: case 5126: return 4; // uint/float
      default: return 4;
    }
  }

  function readComponent(buf, off, ct) {
    const dv = new DataView(buf);
    if (off < 0 || off + compSize(ct) > buf.byteLength) return 0;
    switch (ct) {
      case 5120: return dv.getInt8(off);
      case 5121: return dv.getUint8(off);
      case 5122: return dv.getInt16(off, true);
      case 5123: return dv.getUint16(off, true);
      case 5125: return dv.getUint32(off, true);
      case 5126: return dv.getFloat32(off, true);
      default: return 0;
    }
  }

  function matIdentity() { return [1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]; }
  function matMul(a, b) { // a*b, column-major
    const o = new Array(16);
    for (let c = 0; c < 4; c++) {
      for (let r = 0; r < 4; r++) {
        o[c * 4 + r] = a[0 * 4 + r] * b[c * 4 + 0] + a[1 * 4 + r] * b[c * 4 + 1] + a[2 * 4 + r] * b[c * 4 + 2] + a[3 * 4 + r] * b[c * 4 + 3];
      }
    }
    return o;
  }
  function matFromTRS(t, r, s) {
    const tx = t[0] || 0, ty = t[1] || 0, tz = t[2] || 0;
    const qx = r[0] || 0, qy = r[1] || 0, qz = r[2] || 0, qw = (r[3] == null ? 1 : r[3]);
    const sx = (s[0] == null ? 1 : s[0]), sy = (s[1] == null ? 1 : s[1]), sz = (s[2] == null ? 1 : s[2]);
    const x2 = qx + qx, y2 = qy + qy, z2 = qz + qz;
    const xx = qx * x2, xy = qx * y2, xz = qx * z2;
    const yy = qy * y2, yz = qy * z2, zz = qz * z2;
    const wx = qw * x2, wy = qw * y2, wz = qw * z2;
    // column-major
    return [
      (1 - (yy + zz)) * sx, (xy + wz) * sx, (xz - wy) * sx, 0,
      (xy - wz) * sy, (1 - (xx + zz)) * sy, (yz + wx) * sy, 0,
      (xz + wy) * sz, (yz - wx) * sz, (1 - (xx + yy)) * sz, 0,
      tx, ty, tz, 1
    ];
  }
  function matApply(m, x, y, z) {
    return [
      m[0] * x + m[4] * y + m[8] * z + m[12],
      m[1] * x + m[5] * y + m[9] * z + m[13],
      m[2] * x + m[6] * y + m[10] * z + m[14]
    ];
  }

  function parseGLTFJson(gltf, bin) {
    if (!gltf || !gltf.meshes) return null;
    const outPos = [];
    const outIdx = [];
    let base = 0;

    function addPrimitive(prim, matrix) {
      if (!prim || !prim.attributes || prim.attributes.POSITION == null) return;
      const mode = (prim.mode == null ? 4 : prim.mode);
      if (mode !== 4) return; // TRIANGLES only
      const posAcc = readAccessor(gltf, bin, prim.attributes.POSITION);
      if (!posAcc || posAcc.compCount < 3) return;
      const vcount = posAcc.count;
      for (let i = 0; i < vcount; i++) {
        const x = posAcc.data[i * posAcc.compCount];
        const y = posAcc.data[i * posAcc.compCount + 1];
        const z = posAcc.data[i * posAcc.compCount + 2];
        const p = matApply(matrix, x, y, z);
        outPos.push(p[0], p[1], p[2]);
      }
      if (prim.indices != null) {
        const indAcc = readAccessor(gltf, bin, prim.indices);
        if (indAcc) {
          for (let i = 0; i < indAcc.data.length; i++) outIdx.push(base + (indAcc.data[i] | 0));
        }
      } else {
        for (let i = 0; i < vcount; i++) outIdx.push(base + i);
      }
      base += vcount;
    }

    function walkNode(nodeIndex, parentMat) {
      const node = gltf.nodes && gltf.nodes[nodeIndex];
      if (!node) return;
      let local = matIdentity();
      if (node.matrix && node.matrix.length === 16) local = node.matrix.slice(0, 16);
      else local = matFromTRS(node.translation || [0,0,0], node.rotation || [0,0,0,1], node.scale || [1,1,1]);
      const world = matMul(parentMat, local);
      if (node.mesh != null) {
        const mesh = gltf.meshes[node.mesh];
        if (mesh && mesh.primitives) {
          for (let pi = 0; pi < mesh.primitives.length; pi++) addPrimitive(mesh.primitives[pi], world);
        }
      }
      const kids = node.children || [];
      for (let i = 0; i < kids.length; i++) walkNode(kids[i], world);
    }

    const sceneIndex = (gltf.scene != null ? gltf.scene : 0);
    const scene = gltf.scenes && gltf.scenes[sceneIndex];
    const roots = (scene && scene.nodes) ? scene.nodes : (gltf.nodes ? gltf.nodes.map((_, i) => i) : []);
    for (let i = 0; i < roots.length; i++) walkNode(roots[i], matIdentity());

    return meshFromIndexed(new Float32Array(outPos), new Uint32Array(outIdx));
  }

  function decodeDataUriBuffer(uri) {
    if (typeof uri !== "string") return null;
    const m = uri.match(/^data:([^,]*?),(.*)$/);
    if (!m) return null;
    const meta = m[1] || "";
    const data = m[2] || "";
    const isBase64 = /;base64/i.test(meta);
    if (isBase64) {
      const bin = atob(data.replace(/\s/g, ""));
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      return arr.buffer;
    }
    // plain uri-encoded
    try {
      const txt = decodeURIComponent(data);
      const arr = new Uint8Array(txt.length);
      for (let i = 0; i < txt.length; i++) arr[i] = txt.charCodeAt(i) & 255;
      return arr.buffer;
    } catch (e) { return null; }
  }

  function resolveGLTFBuffer(gltf, glbBin) {
    if (!gltf.buffers || gltf.buffers.length === 0) return new ArrayBuffer(0);
    const b0 = gltf.buffers[0];
    if (b0 && b0.uri) {
      const data = decodeDataUriBuffer(b0.uri);
      if (data) return data;
      return null; // external uri not supported
    }
    // no uri: use glb bin chunk
    if (glbBin) return glbBin;
    return null;
  }

  function parseGLB(buf) {
    if (buf.byteLength < 20) return null;
    const dv = new DataView(buf);
    const magic = dv.getUint32(0, true);
    if (magic !== 0x46546C67) return null; // "glTF"
    const version = dv.getUint32(4, true);
    if (version !== 2) return null;
    const total = dv.getUint32(8, true);
    let off = 12;
    let json = null;
    let bin = null;
    while (off + 8 <= buf.byteLength && off + 8 <= total) {
      const chunkLen = dv.getUint32(off, true);
      const chunkType = dv.getUint32(off + 4, true);
      const chunkStart = off + 8;
      const chunkEnd = chunkStart + chunkLen;
      if (chunkEnd > buf.byteLength) break;
      if (chunkType === 0x4E4F534A) { // JSON
        json = JSON.parse(textFromBytes(buf, chunkStart, chunkEnd));
      } else if (chunkType === 0x004E4942) { // BIN
        bin = buf.slice(chunkStart, chunkEnd);
      }
      off = chunkEnd;
    }
    if (!json) return null;
    const resolved = resolveGLTFBuffer(json, bin || new ArrayBuffer(0));
    if (resolved == null) return null;
    return parseGLTFJson(json, resolved);
  }

  function parseGLTF(buf) {
    let json;
    try { json = JSON.parse(textFromBytes(buf)); } catch (e) { return null; }
    const resolved = resolveGLTFBuffer(json, null);
    if (resolved == null) return null; // external or missing
    return parseGLTFJson(json, resolved);
  }

  function parse(name, arrayBuffer) {
    try {
      if (!arrayBuffer || arrayBuffer.byteLength == null) return null;
      const ext = extOf(name);
      if (ext === "stl") return parseSTL(arrayBuffer);
      if (ext === "obj") return parseOBJ(textFromBytes(arrayBuffer));
      if (ext === "ply") return parsePLY(arrayBuffer);
      if (ext === "glb") return parseGLB(arrayBuffer);
      if (ext === "gltf") return parseGLTF(arrayBuffer);
      return null;
    } catch (e) {
      return null;
    }
  }

  function render(mesh, width, height, opts) {
    opts = opts || {};
    const w = Math.max(1, Math.floor(width || 100));
    const h = Math.max(1, Math.floor(height || 100));
    const dpr = Math.max(1, Math.min(4, (typeof window !== "undefined" && window.devicePixelRatio) || 1));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(w * dpr));
    canvas.height = Math.max(1, Math.round(h * dpr));
    canvas.style.width = w + "px";
    canvas.style.height = h + "px";
    const ctx = canvas.getContext("2d");
    if (!mesh || !mesh.positions || !mesh.indices || mesh.indices.length < 3) return canvas;
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const pos = mesh.positions;
    const idx = mesh.indices;
    const triCount = (idx.length / 3) | 0;
    if (triCount <= 0) { ctx.restore(); return canvas; }

    const bb = mesh.bbox || bboxOf(pos);
    const cx = (bb.min[0] + bb.max[0]) / 2;
    const cy = (bb.min[1] + bb.max[1]) / 2;
    const cz = (bb.min[2] + bb.max[2]) / 2;
    const sx0 = (bb.max[0] - bb.min[0]) || 1;
    const sy0 = (bb.max[1] - bb.min[1]) || 1;
    const sz0 = (bb.max[2] - bb.min[2]) || 1;

    const yaw = (typeof opts.yaw === "number") ? opts.yaw : (-35 * Math.PI / 180);
    const pitch = (typeof opts.pitch === "number") ? opts.pitch : (25 * Math.PI / 180);
    const cyaw = Math.cos(yaw), syaw = Math.sin(yaw);
    const cp = Math.cos(pitch), sp = Math.sin(pitch);

    // precompute projected vertices and rotated coords for depth/sort
    const vcount = (pos.length / 3) | 0;
    const px = new Float32Array(vcount);
    const py = new Float32Array(vcount);
    const pz = new Float32Array(vcount);
    const rx = new Float32Array(vcount);
    const ry = new Float32Array(vcount);
    const rz = new Float32Array(vcount);

    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (let i = 0; i < vcount; i++) {
      const x0 = pos[i * 3] - cx;
      const y0 = pos[i * 3 + 1] - cy;
      const z0 = pos[i * 3 + 2] - cz;
      // rotate Y then X
      const x1 = x0 * cyaw + z0 * syaw;
      const y1 = y0;
      const z1 = -x0 * syaw + z0 * cyaw;
      const x2 = x1;
      const y2 = y1 * cp - z1 * sp;
      const z2 = y1 * sp + z1 * cp;
      rx[i] = x2; ry[i] = y2; rz[i] = z2;
      // orthographic projection: x right, y up -> canvas y down
      const sx = x2;
      const sy = -y2;
      px[i] = sx; py[i] = sy; pz[i] = z2;
      if (sx < minX) minX = sx; if (sx > maxX) maxX = sx;
      if (sy < minY) minY = sy; if (sy > maxY) maxY = sy;
    }
    if (!isFinite(minX) || !isFinite(minY)) { ctx.restore(); return canvas; }
    const bw = (maxX - minX) || 1;
    const bh = (maxY - minY) || 1;
    const margin = 0.08;
    const scale = Math.min((w * (1 - margin * 2)) / bw, (h * (1 - margin * 2)) / bh);
    const ox = w * 0.5 - ((minX + maxX) * 0.5) * scale;
    const oy = h * 0.5 - ((minY + maxY) * 0.5) * scale;

    // painter's algorithm: sort by mean depth (far first = smaller z after rotation? camera looks toward -z in view space)
    // We'll use average rotated z; farther means more negative in this convention? safer: draw largest z-distance first by -z.
    const order = new Uint32Array(triCount);
    const depth = new Float32Array(triCount);
    for (let t = 0; t < triCount; t++) {
      const i0 = idx[t * 3], i1 = idx[t * 3 + 1], i2 = idx[t * 3 + 2];
      order[t] = t;
      // use average z in rotated space; draw far (smallest z) first? for our transform, larger z is closer to viewer.
      depth[t] = (rz[i0] + rz[i1] + rz[i2]) / 3;
    }
    // sort far->near (ascending depth)
    // typed-array friendly quicksort on index array using depth
    function qsort(l, r) {
      while (l < r) {
        let i = l, j = r;
        const pivot = depth[order[(l + r) >> 1]];
        while (i <= j) {
          while (depth[order[i]] < pivot) i++;
          while (depth[order[j]] > pivot) j--;
          if (i <= j) { const tmp = order[i]; order[i] = order[j]; order[j] = tmp; i++; j--; }
        }
        if (j - l < r - i) { if (l < j) qsort(l, j); l = i; } else { if (i < r) qsort(i, r); r = j; }
      }
    }
    qsort(0, triCount - 1);

    const base = hexRGB(opts.color || "#d8c2bd");
    // light from upper left front in rotated space
    let lx = -0.45, ly = 0.75, lz = 0.8;
    const ll = Math.sqrt(lx * lx + ly * ly + lz * lz) || 1;
    lx /= ll; ly /= ll; lz /= ll;
    const ambient = 0.35;
    const drawEdges = triCount < 3000;
    const edgeColor = opts.edge || "rgba(0,0,0,0.25)";

    ctx.lineWidth = 0.6;
    ctx.lineJoin = "round";
    for (let k = 0; k < triCount; k++) {
      const t = order[k];
      const a = idx[t * 3], b = idx[t * 3 + 1], c = idx[t * 3 + 2];
      if (a >= vcount || b >= vcount || c >= vcount) continue;
      // face normal in rotated space for shading + backface culling
      const ax = rx[a], ay = ry[a], az = rz[a];
      const abx = rx[b] - ax, aby = ry[b] - ay, abz = rz[b] - az;
      const acx = rx[c] - ax, acy = ry[c] - ay, acz = rz[c] - az;
      let nx = aby * acz - abz * acy;
      let ny = abz * acx - abx * acz;
      let nz = abx * acy - aby * acx;
      const nl = Math.sqrt(nx * nx + ny * ny + nz * nz);
      if (!nl) continue;
      // back-face culling: keep faces pointing toward viewer (+z in our rotated/view space)
      if (nz <= 0) continue;
      nx /= nl; ny /= nl; nz /= nl;
      const lam = Math.max(0, nx * lx + ny * ly + nz * lz);
      const shade = ambient + (1 - ambient) * lam;
      const rr = Math.max(0, Math.min(255, Math.round(base[0] * shade)));
      const gg = Math.max(0, Math.min(255, Math.round(base[1] * shade)));
      const bb2 = Math.max(0, Math.min(255, Math.round(base[2] * shade)));
      ctx.fillStyle = "rgb(" + rr + "," + gg + "," + bb2 + ")";
      if (drawEdges) ctx.strokeStyle = edgeColor;

      const x0p = px[a] * scale + ox, y0p = py[a] * scale + oy;
      const x1p = px[b] * scale + ox, y1p = py[b] * scale + oy;
      const x2p = px[c] * scale + ox, y2p = py[c] * scale + oy;
      ctx.beginPath();
      ctx.moveTo(x0p, y0p);
      ctx.lineTo(x1p, y1p);
      ctx.lineTo(x2p, y2p);
      ctx.closePath();
      ctx.fill();
      if (drawEdges) ctx.stroke();
    }

    ctx.restore();
    return canvas;
  }

  // ---- self-test ----
  function makeCubeSTLBinary() {
    // 12 triangles, 36 vertices, unit cube 0..1
    const tris = [
      // -Z
      [[0,0,0],[1,1,0],[1,0,0]], [[0,0,0],[0,1,0],[1,1,0]],
      // +Z
      [[0,0,1],[1,0,1],[1,1,1]], [[0,0,1],[1,1,1],[0,1,1]],
      // -Y
      [[0,0,0],[1,0,0],[1,0,1]], [[0,0,0],[1,0,1],[0,0,1]],
      // +Y
      [[0,1,0],[0,1,1],[1,1,1]], [[0,1,0],[1,1,1],[1,1,0]],
      // -X
      [[0,0,0],[0,0,1],[0,1,1]], [[0,0,0],[0,1,1],[0,1,0]],
      // +X
      [[1,0,0],[1,1,1],[1,0,1]], [[1,0,0],[1,1,0],[1,1,1]]
    ];
    const buf = new ArrayBuffer(84 + tris.length * 50);
    const dv = new DataView(buf);
    const u8 = new Uint8Array(buf);
    const header = "binary stl cube";
    for (let i = 0; i < header.length; i++) u8[i] = header.charCodeAt(i);
    dv.setUint32(80, tris.length, true);
    let o = 84;
    for (let t = 0; t < tris.length; t++) {
      const tri = tris[t];
      // normal
      const ax = tri[1][0]-tri[0][0], ay = tri[1][1]-tri[0][1], az = tri[1][2]-tri[0][2];
      const bx = tri[2][0]-tri[0][0], by = tri[2][1]-tri[0][1], bz = tri[2][2]-tri[0][2];
      let nx = ay*bz-az*by, ny = az*bx-ax*bz, nz = ax*by-ay*bx;
      const nl = Math.sqrt(nx*nx+ny*ny+nz*nz) || 1; nx/=nl; ny/=nl; nz/=nl;
      dv.setFloat32(o, nx, true); o += 4;
      dv.setFloat32(o, ny, true); o += 4;
      dv.setFloat32(o, nz, true); o += 4;
      for (let v = 0; v < 3; v++) {
        dv.setFloat32(o, tri[v][0], true); o += 4;
        dv.setFloat32(o, tri[v][1], true); o += 4;
        dv.setFloat32(o, tri[v][2], true); o += 4;
      }
      dv.setUint16(o, 0, true); o += 2;
    }
    return buf;
  }

  function makeCubeSTLAscii() {
    return (
      "solid cube\n" +
      "  facet normal 0 0 -1\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 1 1 0\n" +
      "      vertex 1 0 0\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 0 -1\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 0 1 0\n" +
      "      vertex 1 1 0\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 0 1\n" +
      "    outer loop\n" +
      "      vertex 0 0 1\n" +
      "      vertex 1 0 1\n" +
      "      vertex 1 1 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 0 1\n" +
      "    outer loop\n" +
      "      vertex 0 0 1\n" +
      "      vertex 1 1 1\n" +
      "      vertex 0 1 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 -1 0\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 1 0 0\n" +
      "      vertex 1 0 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 -1 0\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 1 0 1\n" +
      "      vertex 0 0 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 1 0\n" +
      "    outer loop\n" +
      "      vertex 0 1 0\n" +
      "      vertex 0 1 1\n" +
      "      vertex 1 1 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 0 1 0\n" +
      "    outer loop\n" +
      "      vertex 0 1 0\n" +
      "      vertex 1 1 1\n" +
      "      vertex 1 1 0\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal -1 0 0\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 0 0 1\n" +
      "      vertex 0 1 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal -1 0 0\n" +
      "    outer loop\n" +
      "      vertex 0 0 0\n" +
      "      vertex 0 1 1\n" +
      "      vertex 0 1 0\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 1 0 0\n" +
      "    outer loop\n" +
      "      vertex 1 0 0\n" +
      "      vertex 1 1 1\n" +
      "      vertex 1 0 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "  facet normal 1 0 0\n" +
      "    outer loop\n" +
      "      vertex 1 0 0\n" +
      "      vertex 1 1 0\n" +
      "      vertex 1 1 1\n" +
      "    endloop\n" +
      "  endfacet\n" +
      "endsolid cube\n"
    );
  }

  function makeCubeOBJ() {
    // cube with quads and negative indices to exercise both features
    return [
      "v 0 0 0",
      "v 1 0 0",
      "v 1 1 0",
      "v 0 1 0",
      "v 0 0 1",
      "v 1 0 1",
      "v 1 1 1",
      "v 0 1 1",
      "# quads (fan-triangulated -> 2 tris each = 12 total)",
      "f 1 2 3 4",
      "f 5 6 7 8",
      "f 1 2 6 5",
      "f 2 3 7 6",
      "f 3 4 8 7",
      "f 4 1 5 8"
    ].join("\n") + "\n# negative index variant\n" +
    // also add a separate obj using negative refs in a small test by parsing separately? not needed; main one is enough
    "";
  }

  function makeCubeOBJNegative() {
    // same cube but last face uses negative indices
    return [
      "v 0 0 0",
      "v 1 0 0",
      "v 1 1 0",
      "v 0 1 0",
      "v 0 0 1",
      "v 1 0 1",
      "v 1 1 1",
      "v 0 1 1",
      "f -8 -7 -6 -5",
      "f -4 -3 -2 -1",
      "f 1 2 6 5",
      "f 2 3 7 6",
      "f 3 4 8 7",
      "f 4 1 5 8"
    ].join("\n");
  }

  function makeAsciiPLY() {
    return [
      "ply",
      "format ascii 1.0",
      "element vertex 8",
      "property float x",
      "property float y",
      "property float z",
      "element face 6",
      "property list uchar int vertex_indices",
      "end_header",
      "0 0 0",
      "1 0 0",
      "1 1 0",
      "0 1 0",
      "0 0 1",
      "1 0 1",
      "1 1 1",
      "0 1 1",
      "4 0 1 2 3",
      "4 4 5 6 7",
      "4 0 1 5 4",
      "4 1 2 6 5",
      "4 2 3 7 6",
      "4 3 0 4 7",
      ""
    ].join("\n");
  }

  function makeBinaryPLY() {
    // little endian binary ply cube, 8 vertices, 6 quad faces
    const header = [
      "ply",
      "format binary_little_endian 1.0",
      "element vertex 8",
      "property float x",
      "property float y",
      "property float z",
      "element face 6",
      "property list uchar int vertex_indices",
      "end_header\n"
    ].join("\n");
    const headerBytes = [];
    for (let i = 0; i < header.length; i++) headerBytes.push(header.charCodeAt(i));
    const verts = [
      [0,0,0],[1,0,0],[1,1,0],[0,1,0],
      [0,0,1],[1,0,1],[1,1,1],[0,1,1]
    ];
    const faces = [
      [0,1,2,3],[4,5,6,7],[0,1,5,4],[1,2,6,5],[2,3,7,6],[3,0,4,7]
    ];
    const bodySize = verts.length * 12 + faces.length * (1 + 4 * 4);
    const buf = new ArrayBuffer(headerBytes.length + bodySize);
    const u8 = new Uint8Array(buf);
    u8.set(headerBytes, 0);
    const dv = new DataView(buf);
    let o = headerBytes.length;
    for (let i = 0; i < verts.length; i++) {
      dv.setFloat32(o, verts[i][0], true); o += 4;
      dv.setFloat32(o, verts[i][1], true); o += 4;
      dv.setFloat32(o, verts[i][2], true); o += 4;
    }
    for (let i = 0; i < faces.length; i++) {
      dv.setUint8(o, faces[i].length); o += 1;
      for (let j = 0; j < faces[i].length; j++) { dv.setInt32(o, faces[i][j], true); o += 4; }
    }
    return buf;
  }

  function makeMinimalGLB() {
    // cube mesh with uint16 indices, node has translation
    const positions = new Float32Array([
      0,0,0, 1,0,0, 1,1,0, 0,1,0, 0,0,1, 1,0,1, 1,1,1, 0,1,1
    ]);
    const indices = new Uint16Array([
      0,1,2, 0,2,3,
      4,5,6, 4,6,7,
      0,1,5, 0,5,4,
      1,2,6, 1,6,5,
      2,3,7, 2,7,6,
      3,0,4, 3,4,7
    ]);
    const posBytes = new Uint8Array(positions.buffer);
    const indBytes = new Uint8Array(indices.buffer);
    // pad to 4 bytes
    const pad = (arr, padByte) => {
      const rem = arr.length % 4;
      if (!rem) return arr;
      const out = new Uint8Array(arr.length + (4 - rem));
      out.set(arr, 0);
      for (let i = arr.length; i < out.length; i++) out[i] = padByte || 0;
      return out;
    };
    const posPadded = pad(posBytes, 0);
    // indices start offset must align to 4? easier just concat with padding
    const indOffset = posPadded.length;
    const binArr = new Uint8Array(indOffset + pad(indBytes, 0).length);
    binArr.set(posPadded, 0);
    binArr.set(pad(indBytes, 0), indOffset);

    const gltf = {
      asset: { version: "2.0" },
      scene: 0,
      scenes: [{ nodes: [0] }],
      nodes: [{ mesh: 0, translation: [1, 2, 3] }],
      meshes: [{ primitives: [{ attributes: { POSITION: 0 }, indices: 1, mode: 4 }] }],
      accessors: [
        { bufferView: 0, componentType: 5126, count: 8, type: "VEC3", min: [0,0,0], max: [1,1,1] },
        { bufferView: 1, componentType: 5123, count: 36, type: "SCALAR" }
      ],
      bufferViews: [
        { buffer: 0, byteOffset: 0, byteLength: posBytes.length },
        { buffer: 0, byteOffset: indOffset, byteLength: indBytes.length }
      ],
      buffers: [{ byteLength: binArr.length }]
    };
    const jsonStr = JSON.stringify(gltf);
    let jsonBytes = [];
    for (let i = 0; i < jsonStr.length; i++) jsonBytes.push(jsonStr.charCodeAt(i) & 255);
    while (jsonBytes.length % 4) jsonBytes.push(0x20); // space padding for JSON chunk
    const binPadded = binArr;
    const total = 12 + 8 + jsonBytes.length + 8 + binPadded.length;
    const buf = new ArrayBuffer(total);
    const dv = new DataView(buf);
    const u8 = new Uint8Array(buf);
    let o = 0;
    dv.setUint32(o, 0x46546C67, true); o += 4; // glTF
    dv.setUint32(o, 2, true); o += 4;
    dv.setUint32(o, total, true); o += 4;
    dv.setUint32(o, jsonBytes.length, true); o += 4;
    dv.setUint32(o, 0x4E4F534A, true); o += 4;
    u8.set(jsonBytes, o); o += jsonBytes.length;
    dv.setUint32(o, binPadded.length, true); o += 4;
    dv.setUint32(o, 0x004E4942, true); o += 4;
    u8.set(binPadded, o); o += binPadded.length;
    return buf;
  }

  function makeGLTFDataUri() {
    // same cube but as .gltf JSON with embedded base64 buffer containing positions+indices
    const positions = new Float32Array([
      0,0,0, 1,0,0, 1,1,0, 0,1,0, 0,0,1, 1,0,1, 1,1,1, 0,1,1
    ]);
    const indices = new Uint16Array([
      0,1,2, 0,2,3,
      4,5,6, 4,6,7,
      0,1,5, 0,5,4,
      1,2,6, 1,6,5,
      2,3,7, 2,7,6,
      3,0,4, 3,4,7
    ]);
    const posBytes = new Uint8Array(positions.buffer);
    const indBytes = new Uint8Array(indices.buffer);
    const posPaddedLen = posBytes.length;
    const indOffset = posPaddedLen;
    const bin = new Uint8Array(indOffset + indBytes.length + (indBytes.length % 2 ? 1 : 0));
    bin.set(posBytes, 0);
    bin.set(indBytes, indOffset);
    let binary = "";
    for (let i = 0; i < bin.length; i++) binary += String.fromCharCode(bin[i]);
    const b64 = btoa(binary);
    const gltf = {
      asset: { version: "2.0" },
      scene: 0,
      scenes: [{ nodes: [0] }],
      nodes: [{ mesh: 0 }],
      meshes: [{ primitives: [{ attributes: { POSITION: 0 }, indices: 1 }] }],
      accessors: [
        { bufferView: 0, componentType: 5126, count: 8, type: "VEC3" },
        { bufferView: 1, componentType: 5123, count: 36, type: "SCALAR" }
      ],
      bufferViews: [
        { buffer: 0, byteOffset: 0, byteLength: posBytes.length },
        { buffer: 0, byteOffset: indOffset, byteLength: indBytes.length }
      ],
      buffers: [{ uri: "data:application/octet-stream;base64," + b64, byteLength: bin.length }]
    };
    return JSON.stringify(gltf);
  }

  function hasNonTransparentPixel(canvas) {
    const ctx = canvas.getContext("2d");
    const w = canvas.width, h = canvas.height;
    if (!w || !h) return false;
    // sample middle region
    const x0 = Math.floor(w * 0.35), x1 = Math.floor(w * 0.65);
    const y0 = Math.floor(h * 0.35), y1 = Math.floor(h * 0.65);
    const data = ctx.getImageData(x0, y0, Math.max(1, x1 - x0), Math.max(1, y1 - y0)).data;
    for (let i = 3; i < data.length; i += 4) {
      if (data[i] > 0) return true;
    }
    return false;
  }

  function checkMesh(mesh) {
    return !!(mesh && mesh.triangles === 12 && mesh.positions && mesh.indices && mesh.indices.length === 36);
  }

  function _selfTest() {
    const cases = [];
    const add = (name, buf) => {
      const mesh = parse(name, buf);
      let ok = checkMesh(mesh);
      let canvas = null;
      if (ok) {
        canvas = render(mesh, 120, 120, { color: "#d8c2bd" });
        ok = !!(canvas && canvas.width > 0 && hasNonTransparentPixel(canvas));
      }
      cases.push({ name: name, ok: !!ok, triangles: mesh ? mesh.triangles : 0 });
    };

    add("cube.stl", makeCubeSTLBinary());
    add("cube-ascii.stl", (function(){ const s = makeCubeSTLAscii(); const a = new Uint8Array(s.length); for (let i=0;i<s.length;i++) a[i]=s.charCodeAt(i); return a.buffer; })());
    add("cube.obj", (function(){ const s = makeCubeOBJ(); const a = new Uint8Array(s.length); for (let i=0;i<s.length;i++) a[i]=s.charCodeAt(i); return a.buffer; })());
    add("cube-neg.obj", (function(){ const s = makeCubeOBJNegative(); const a = new Uint8Array(s.length); for (let i=0;i<s.length;i++) a[i]=s.charCodeAt(i); return a.buffer; })());
    add("cube.ply", (function(){ const s = makeAsciiPLY(); const a = new Uint8Array(s.length); for (let i=0;i<s.length;i++) a[i]=s.charCodeAt(i); return a.buffer; })());
    add("cube-binary.ply", makeBinaryPLY());
    add("cube.glb", makeMinimalGLB());
    add("cube.gltf", (function(){ const s = makeGLTFDataUri(); const a = new Uint8Array(s.length); for (let i=0;i<s.length;i++) a[i]=s.charCodeAt(i); return a.buffer; })());
    return cases;
  }

  window.Model3D = { parse: parse, render: render, _selfTest: _selfTest };
})();
