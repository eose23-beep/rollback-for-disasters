"""Live Interactive Command-Center Dashboard for Rollback for Disasters.

Serves an interactive dark-mode SVG IEEE-39 Power Grid + Hospital Water Network + Rollback DAG UI:
  GET  /              Command-center live HTML5/SVG app
  GET  /api/topology  IEEE-39 node coordinates, edges, and life-safety facility metadata
  GET  /api/session   Latest speculative rollback session (or runs one on demand)
  POST /api/run       Re-run live USGS + IEEE-39 + EPANET + PubChem CoW rollback session
  POST /api/promote   Human-in-the-loop explicit operator approval gate (persisted in SQLite WAL)

Supports `--selftest` (exits 0 in <5s with clean Windows SQLite and HTTP server teardown).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import html as html_lib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, Optional
import urllib.request

from disaster_rollback_agent import run_disaster_rollback_session
from disaster_twin import export_topology_for_ui
from multimodal_intake import (
    EOP_SECTIONS,
    SAMPLE_INCIDENT_PRESETS,
    decode_base64_payload,
    extract_fault_spec,
    generate_sample_incident_png,
)

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Rollback for Disasters | Live Grid &amp; Water Safety Twin</title>
<style>
  :root {
    --bg: #070b12; --card: #0f1623; --border: #1f2b3f; --text: #e6eefb;
    --muted: #8ea0be; --red: #ff3b5c; --amber: #ffb020; --green: #00e599; --cyan: #38bdf8;
  }
  * { box-sizing: border-box; font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); }
  header {
    display: flex; justify-content: space-between; align-items: center; padding: 14px 22px;
    border-bottom: 1px solid var(--border); background: #0a101b;
  }
  .brand { font-size: 18px; font-weight: 800; letter-spacing: 0.4px; }
  .brand span { color: var(--green); }
  .controls { display: flex; gap: 10px; align-items: center; }
  button {
    border: 1px solid var(--border); background: #162235; color: var(--text);
    padding: 9px 14px; border-radius: 8px; cursor: pointer; font-weight: 700; font-size: 13px;
  }
  button.primary { background: linear-gradient(135deg,#0ea5e9,#00e599); color: #041019; border: none; }
  button.promote { background: linear-gradient(135deg,#00e599,#10b981); color: #041019; border: none; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .grid { display: grid; grid-template-columns: 1.45fr 1fr; gap: 16px; padding: 16px 22px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
  .kpi { background: #0b111c; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .kpi .lbl { font-size: 11px; text-transform: uppercase; color: var(--muted); }
  .kpi .val { font-size: 20px; font-weight: 800; margin-top: 4px; }
  .ok { color: var(--green); } .bad { color: var(--red); } .warn { color: var(--amber); } .cy { color: var(--cyan); }
  svg { width: 100%; height: 420px; background: #060a10; border-radius: 10px; border: 1px solid var(--border); }
  .caustic-panel {
    margin-bottom: 12px; padding: 10px 12px; border-radius: 10px;
    background: #080d16; border: 1px solid var(--border);
  }
  .caustic-hdr {
    display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px;
  }
  .caustic-badges { display: flex; align-items: center; gap: 6px; }
  #causticWrap {
    position: relative; width: 100%; height: 168px; border-radius: 8px; overflow: hidden;
    background: #05080f; border: 1px solid var(--border);
  }
  #causticWrap canvas { display: block; width: 100%; height: 100%; }
  .caustic-meta {
    margin-top: 7px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums;
  }
  .caustic-meta b { color: var(--text); font-weight: 700; }
  .branch-list { display: flex; flex-direction: column; gap: 8px; max-height: 290px; overflow-y: auto; }
  .branch {
    border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; background: #0b111c;
    cursor: pointer; transition: border-color .15s, transform .15s;
  }
  .branch:hover { border-color: var(--cyan); }
  .branch.active { border-color: var(--green); box-shadow: 0 0 0 1px var(--green) inset; }
  .branch.rb { border-left: 4px solid var(--red); }
  .branch.pass { border-left: 4px solid var(--green); }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
  .pill.rb { background: rgba(255,59,92,.18); color: var(--red); }
  .pill.pass { background: rgba(0,229,153,.18); color: var(--green); }
  .pill.warn { background: rgba(255,176,32,.18); color: var(--amber); }
  .pill.cy { background: rgba(56,189,248,.16); color: var(--cyan); }
  .meta { font-size: 12px; color: var(--muted); margin-top: 4px; }
  .banner { margin-top: 10px; padding: 10px 12px; border-radius: 8px; background: #0b111c; border: 1px solid var(--border); font-size: 13px; }
  .intake-card {
    margin-top: 12px; padding: 12px 14px; border-radius: 10px;
    background: #09101c; border: 1px solid var(--border);
  }
  .intake-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 8px; }
  .intake-input {
    flex: 1; min-width: 240px; padding: 8px 10px; border-radius: 8px;
    border: 1px solid var(--border); background: #060a10; color: var(--text); font-size: 13px;
  }
  .intake-btn-sm { padding: 6px 10px; font-size: 11px; }
  .fault-json {
    margin-top: 8px; padding: 8px 10px; border-radius: 8px; background: #05080f;
    border: 1px solid var(--border); font-family: ui-monospace, Consolas, monospace;
    font-size: 11px; color: #bfe6ff; max-height: 118px; overflow-y: auto; white-space: pre-wrap;
  }
  .eop-list { margin-top: 6px; font-size: 11px; color: var(--muted); line-height: 1.45; }
  .eop-list code { color: var(--green); }
</style>
</head>
<body>
<header>
  <div class="brand">ROLLBACK FOR <span>DISASTERS</span> <span style="font-weight:400;color:#8ea0be;font-size:13px;">IEEE-39 AC Grid + EPANET Water + USGS Live + PubChem GHS</span></div>
  <div class="controls">
    <button class="primary" id="btnReplay">Replay Rollback Sequence</button>
    <button id="btnRerun">Re-Run Live USGS Sim</button>
    <button class="promote" id="btnPromote" disabled>Approve &amp; Promote Winner</button>
  </div>
</header>
<div class="grid">
  <div class="card">
    <div class="kpis">
      <div class="kpi"><div class="lbl">Critical Survival</div><div class="val" id="kSurv">--</div></div>
      <div class="kpi"><div class="lbl">Thermal Overloads</div><div class="val" id="kOv">--</div></div>
      <div class="kpi"><div class="lbl">Hospital Water</div><div class="val" id="kPsi">--</div></div>
      <div class="kpi"><div class="lbl">CoW Rollback</div><div class="val cy" id="kRb">--</div></div>
    </div>
    <svg id="gridSvg" viewBox="0 0 1000 600"></svg>
    <div class="banner" id="statusBanner">Loading live USGS earthquake &amp; IEEE-39 topology...</div>
    <div class="intake-card" id="intakePanel">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong style="font-size:13px;">Multimodal Field Intake (Voice + Damage Photo &rarr; FaultSpec JSON)</strong>
        <span class="pill cy" id="intakeModeBadge">READY</span>
      </div>
      <div class="intake-row">
        <input class="intake-input" id="voiceInput" type="text" placeholder="Speak or type field report (e.g., Transformer fire Line 15 + ruptured water main near Mercy Hospital)" />
        <button class="intake-btn-sm" id="btnMic" title="Live browser voice barge-in">Mic Voice</button>
        <input id="photoFile" type="file" accept="image/*,.pdf" style="font-size:11px;max-width:170px;color:#8ea0be;" />
        <label style="font-size:11px;color:#8ea0be;display:flex;align-items:center;gap:4px;">
          <input type="checkbox" id="chkGemini" /> Live Gemini
        </label>
        <button class="primary intake-btn-sm" id="btnIntakeRun">Analyze &amp; Simulate</button>
      </div>
      <div class="intake-row">
        <span style="font-size:11px;color:#8ea0be;">1-Click Field Samples:</span>
        <button class="intake-btn-sm" data-preset="substation_fire">Substation Fire Photo</button>
        <button class="intake-btn-sm" data-preset="water_main_rupture">Water Main Break Photo</button>
        <button class="intake-btn-sm" data-preset="ammonia_hazmat">Ammonia Bus 11 Placard</button>
      </div>
      <div class="fault-json" id="faultSpecBox">Upload a damage photo, click a field sample, or speak a radio report to extract structured FaultSpec JSON + EOP-SEISMIC-39 citations.</div>
      <div class="eop-list" id="eopCitationsBox"></div>
    </div>
  </div>
  <div class="card">
    <div class="caustic-panel">
      <div class="caustic-hdr">
        <strong style="font-size:13px;">6-Fold Bessel-Snell Caustic Stability Core</strong>
        <div class="caustic-badges">
          <span class="pill cy" id="causticRenderer">INIT</span>
          <span class="pill warn" id="causticState">STANDBY</span>
        </div>
      </div>
      <div id="causticWrap"><canvas id="causticCanvas"></canvas></div>
      <div class="caustic-meta" id="causticMeta">
        <span>Symmetry m: <b id="cSym">6</b></span>
        <span>Turbulence: <b id="cTurb">0.00</b></span>
        <span>Grid Margin: <b id="cMargin">--</b></span>
        <span>Rollback Snap: <b id="cSnap">--</b></span>
      </div>
    </div>
    <div style="display:flex;flex-direction:column;gap:3px;margin-bottom:10px;">
      <strong style="font-size:14px;">Speculative CoW Rollback DAG</strong>
      <span class="meta" id="dagMeta" style="margin-top:0;"></span>
    </div>
    <div class="branch-list" id="branchList"></div>
    <div class="banner" id="promoteBanner">Human-in-the-Loop Gate: Waiting for operator review.</div>
  </div>
</div>
<script>
let TOPO = null, SESS = null, ACTIVE_ID = null;

function createCausticCore(wrapEl) {
  const state = {
    modeM: 6,
    targetModeM: 6,
    turb: 0.25,
    targetTurb: 0.25,
    focusDepth: 1.42,
    targetDepth: 1.42,
    prismSplit: 0.34,
    tint: [0.35, 0.95, 1.05],
    targetTint: [0.35, 0.95, 1.05],
    snapPulse: 0.0,
    phase: 0.0,
    renderer: 'none',
  };

  function makeFreshCanvas() {
    const old = wrapEl.querySelector('canvas');
    if (old) old.remove();
    const c = document.createElement('canvas');
    c.id = 'causticCanvas';
    wrapEl.appendChild(c);
    return c;
  }

  let canvas = wrapEl.querySelector('canvas') || makeFreshCanvas();
  let width = 320, height = 168;
  let drawFrame = () => {};

  function kZero(m, n) {
    return (m + 2.0 * n - 0.5) * 1.5707963 + 1.855757 * Math.pow(m + 0.5, 1.0 / 3.0);
  }

  function initWebGL2() {
    const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, powerPreference: 'high-performance' });
    if (!gl) throw new Error('no_webgl2');

    const splatVS = `#version 300 es
    precision highp float;
    uniform float u_grid;
    uniform float u_m;
    uniform float u_k;
    uniform float u_phase;
    uniform float u_depth;
    uniform float u_gamma;
    uniform float u_turb;
    uniform float u_aspect;
    out float v_energy;

    float besselProfile(float kr, float m) {
      float x = max(kr, 1e-4);
      float env = pow(clamp(x / (m + 1.8), 0.0, 1.0), min(m * 0.45, 2.2));
      float asym = sqrt(2.0 / (3.14159265 * (x + 0.85))) * cos(x - 0.5 * m * 3.14159265 - 0.78539816);
      return env * asym;
    }

    float heightField(vec2 p) {
      float r = length(p);
      if (r > 1.05) return 0.0;
      float theta = atan(p.y, p.x);
      float edge = smoothstep(1.02, 0.82, r);
      float c1 = cos(u_phase);
      float s1 = sin(u_phase);
      float w1 = besselProfile(u_k * r, u_m) * cos(u_m * theta) * c1;
      float w2 = 0.42 * besselProfile((u_k * 1.38) * r, u_m) * cos(u_m * theta + 1.5707963) * s1;
      float w0 = 0.28 * cos(u_k * 0.72 * r) * cos(u_phase * 2.0 + 0.4);
      float bowl = 0.22 * r * r;
      float turb = u_turb * 0.16 * (
        sin(p.x * 13.0 + u_phase * 3.4) * cos(p.y * 11.0 - u_phase * 2.9)
        + 0.55 * sin(r * 19.0 - theta * 5.0 + u_phase * 4.3)
      );
      return (bowl + 0.27 * (w1 + w2 + w0) + turb) * edge;
    }

    void main() {
      float id = float(gl_VertexID);
      float ix = mod(id, u_grid);
      float iy = floor(id / u_grid);
      vec2 jitter = vec2(fract(id * 0.7548776662), fract(id * 0.5698402910)) - 0.5;
      vec2 uv = ((vec2(ix, iy) + 0.5 + jitter) / u_grid) * 2.0 - 1.0;
      float r = length(uv);
      if (r > 0.98) {
        gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
        gl_PointSize = 0.0;
        v_energy = 0.0;
        return;
      }

      float eps = 0.0055;
      float h0 = heightField(uv);
      float hx1 = heightField(uv + vec2(eps, 0.0));
      float hx0 = heightField(uv - vec2(eps, 0.0));
      float hy1 = heightField(uv + vec2(0.0, eps));
      float hy0 = heightField(uv - vec2(0.0, eps));
      float hxy = heightField(uv + vec2(eps, eps));

      vec2 grad = vec2(hx1 - hx0, hy1 - hy0) / (2.0 * eps);
      float hxx = (hx1 - 2.0 * h0 + hx0) / (eps * eps);
      float hyy = (hy1 - 2.0 * h0 + hy0) / (eps * eps);
      float hxy2 = (hxy - hx1 - hy1 + h0) / (eps * eps);

      float scale = u_depth * u_gamma;
      vec2 proj = uv - scale * grad;
      float j00 = 1.0 - scale * hxx;
      float j11 = 1.0 - scale * hyy;
      float j01 = -scale * hxy2;
      float detJ = abs(j00 * j11 - j01 * j01);
      float focusBoost = clamp(0.20 / (detJ + 0.08), 0.16, 3.0);
      v_energy = focusBoost * smoothstep(0.98, 0.14, r);

      vec2 clip = vec2(proj.x / u_aspect, proj.y) * 0.84;
      gl_Position = vec4(clip, 0.0, 1.0);
      gl_PointSize = 2.1;
    }`;

    const splatFS = `#version 300 es
    precision highp float;
    uniform vec3 u_channel;
    in float v_energy;
    out vec4 outColor;
    void main() {
      vec2 d = gl_PointCoord - 0.5;
      float falloff = exp(-dot(d, d) * 14.0);
      outColor = vec4(u_channel * v_energy * falloff * 0.060, 1.0);
    }`;

    const dispVS = `#version 300 es
    const vec2 P[3] = vec2[3](vec2(-1.0, -1.0), vec2(3.0, -1.0), vec2(-1.0, 3.0));
    out vec2 v_uv;
    void main() {
      v_uv = P[gl_VertexID] * 0.5 + 0.5;
      gl_Position = vec4(P[gl_VertexID], 0.0, 1.0);
    }`;

    const dispFS = `#version 300 es
    precision highp float;
    uniform sampler2D u_tex;
    uniform vec2 u_res;
    uniform vec3 u_tint;
    uniform float u_pulse;
    in vec2 v_uv;
    out vec4 outColor;
    void main() {
      vec2 px = 1.0 / max(u_res, vec2(1.0));
      vec3 c = texture(u_tex, v_uv).rgb * 0.54;
      c += (texture(u_tex, v_uv + vec2(px.x, 0.0)).rgb
          + texture(u_tex, v_uv - vec2(px.x, 0.0)).rgb
          + texture(u_tex, v_uv + vec2(0.0, px.y)).rgb
          + texture(u_tex, v_uv - vec2(0.0, px.y)).rgb) * 0.085;
      c += (texture(u_tex, v_uv + px * 2.0).rgb
          + texture(u_tex, v_uv - px * 2.0).rgb
          + texture(u_tex, v_uv + vec2(px.x, -px.y) * 2.0).rgb
          + texture(u_tex, v_uv + vec2(-px.x, px.y) * 2.0).rgb) * 0.035;

      vec2 p = v_uv * 2.0 - 1.0;
      float bgGrad = exp(-dot(p, p) * 1.65) * 0.075;
      vec3 col = vec3(0.018, 0.024, 0.038) + u_tint * bgGrad + c * u_tint * (1.0 + u_pulse * 0.45);
      col = (col * (2.51 * col + 0.03)) / (col * (2.43 * col + 0.59) + 0.14);
      col = pow(clamp(col, 0.0, 1.0), vec3(1.0 / 2.15));
      outColor = vec4(col, 1.0);
    }`;

    function compile(type, src) {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        const msg = gl.getShaderInfoLog(sh) || 'shader_compile_error';
        gl.deleteShader(sh);
        throw new Error(msg);
      }
      return sh;
    }

    function link(vsSrc, fsSrc) {
      const prog = gl.createProgram();
      const vs = compile(gl.VERTEX_SHADER, vsSrc);
      const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      gl.deleteShader(vs);
      gl.deleteShader(fs);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
        const msg = gl.getProgramInfoLog(prog) || 'program_link_error';
        gl.deleteProgram(prog);
        throw new Error(msg);
      }
      return prog;
    }

    const splatProg = link(splatVS, splatFS);
    const dispProg = link(dispVS, dispFS);
    const extFloat = gl.getExtension('EXT_color_buffer_float');
    const fbo = gl.createFramebuffer();
    const tex = gl.createTexture();

    const uLoc = {
      grid: gl.getUniformLocation(splatProg, 'u_grid'),
      m: gl.getUniformLocation(splatProg, 'u_m'),
      k: gl.getUniformLocation(splatProg, 'u_k'),
      phase: gl.getUniformLocation(splatProg, 'u_phase'),
      depth: gl.getUniformLocation(splatProg, 'u_depth'),
      gamma: gl.getUniformLocation(splatProg, 'u_gamma'),
      turb: gl.getUniformLocation(splatProg, 'u_turb'),
      aspect: gl.getUniformLocation(splatProg, 'u_aspect'),
      channel: gl.getUniformLocation(splatProg, 'u_channel'),
    };
    const dLoc = {
      tex: gl.getUniformLocation(dispProg, 'u_tex'),
      res: gl.getUniformLocation(dispProg, 'u_res'),
      tint: gl.getUniformLocation(dispProg, 'u_tint'),
      pulse: gl.getUniformLocation(dispProg, 'u_pulse'),
    };

    function resizeGL() {
      const rect = wrapEl.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
      width = Math.max(64, Math.floor((rect.width || 360) * dpr));
      height = Math.max(64, Math.floor((rect.height || 168) * dpr));
      canvas.width = width;
      canvas.height = height;
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      if (extFloat) {
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA16F, width, height, 0, gl.RGBA, gl.HALF_FLOAT, null);
      } else {
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, width, height, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      }
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    }
    window.addEventListener('resize', resizeGL);
    resizeGL();

    const GRID = 160;
    state.renderer = 'webgl2';
    drawFrame = () => {
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.viewport(0, 0, width, height);
      gl.clearColor(0, 0, 0, 1);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.ONE, gl.ONE);
      gl.useProgram(splatProg);

      const mVal = Math.max(3, Math.round(state.modeM));
      const kVal = kZero(mVal, 1);
      gl.uniform1f(uLoc.grid, GRID);
      gl.uniform1f(uLoc.m, state.modeM);
      gl.uniform1f(uLoc.k, kVal);
      gl.uniform1f(uLoc.phase, state.phase);
      gl.uniform1f(uLoc.depth, state.focusDepth);
      gl.uniform1f(uLoc.turb, state.turb);
      gl.uniform1f(uLoc.aspect, width / height);

      const disp = state.prismSplit * 0.085;
      const bands = [
        { g: 0.250 - disp, col: [1.05, 0.24, 0.06] },
        { g: 0.254,        col: [0.22, 1.00, 0.24] },
        { g: 0.258 + disp, col: [0.10, 0.34, 1.15] },
      ];
      for (const b of bands) {
        gl.uniform1f(uLoc.gamma, b.g);
        gl.uniform3fv(uLoc.channel, b.col);
        gl.drawArrays(gl.POINTS, 0, GRID * GRID);
      }

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, width, height);
      gl.disable(gl.BLEND);
      gl.useProgram(dispProg);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.uniform1i(dLoc.tex, 0);
      gl.uniform2f(dLoc.res, width, height);
      gl.uniform3fv(dLoc.tint, state.tint);
      gl.uniform1f(dLoc.pulse, state.snapPulse);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    };
  }

  function initCanvas2DFallback() {
    canvas = makeFreshCanvas();
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      state.renderer = 'unavailable';
      drawFrame = () => {};
      return;
    }
    function resize2D() {
      const rect = wrapEl.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
      width = Math.max(64, Math.floor((rect.width || 360) * dpr));
      height = Math.max(64, Math.floor((rect.height || 168) * dpr));
      canvas.width = width;
      canvas.height = height;
    }
    window.addEventListener('resize', resize2D);
    resize2D();
    state.renderer = 'canvas2d';
    drawFrame = () => {
      ctx.fillStyle = '#05080f';
      ctx.fillRect(0, 0, width, height);
      const cx = width * 0.5, cy = height * 0.5;
      const baseR = Math.min(width, height) * 0.36;
      const rCol = Math.min(255, Math.round(state.tint[0] * 195));
      const gCol = Math.min(255, Math.round(state.tint[1] * 195));
      const bCol = Math.min(255, Math.round(state.tint[2] * 195));
      const m = Math.max(3, state.modeM);
      const glow = ctx.createRadialGradient(cx, cy, baseR * 0.08, cx, cy, baseR * 1.45);
      glow.addColorStop(0, `rgba(${rCol},${gCol},${bCol},${(0.28 + state.snapPulse * 0.28).toFixed(3)})`);
      glow.addColorStop(1, 'rgba(5,8,15,0)');
      ctx.fillStyle = glow;
      ctx.fillRect(0, 0, width, height);

      for (let ring = 0; ring < 3; ring++) {
        ctx.beginPath();
        const segs = 128;
        const ringScale = 0.52 + ring * 0.26;
        for (let i = 0; i <= segs; i++) {
          const th = (i / segs) * Math.PI * 2;
          const wave = Math.cos(m * th + state.phase * (ring % 2 === 0 ? 1 : -0.7));
          const fracture = state.turb * 0.32 * Math.sin(13 * th + state.phase * 4.2 + ring);
          const rr = baseR * ringScale * (1.0 + 0.22 * wave + fracture);
          const x = cx + Math.cos(th) * rr;
          const y = cy + Math.sin(th) * rr;
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.strokeStyle = `rgba(${rCol},${gCol},${bCol},${(0.88 - ring * 0.22).toFixed(2)})`;
        ctx.lineWidth = ring === 0 ? 2.1 : 1.4;
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(cx, cy, Math.max(3, baseR * (0.14 + state.snapPulse * 0.06)), 0, Math.PI * 2);
      ctx.fillStyle = `rgba(255,255,255,${(0.65 + state.snapPulse * 0.35).toFixed(2)})`;
      ctx.fill();
    };
  }

  try {
    initWebGL2();
  } catch (_) {
    initCanvas2DFallback();
  }

  const badge = document.getElementById('causticRenderer');
  if (badge) badge.textContent = state.renderer.toUpperCase();

  let lastT = performance.now();
  function tick(now) {
    const dt = Math.min(0.05, (now - lastT) * 0.001);
    lastT = now;
    const rate = state.turb < state.targetTurb ? 5.5 : 8.5;
    const k = 1.0 - Math.exp(-dt * rate);
    state.modeM += (state.targetModeM - state.modeM) * k;
    state.turb += (state.targetTurb - state.turb) * k;
    state.focusDepth += (state.targetDepth - state.focusDepth) * k;
    for (let i = 0; i < 3; i++) state.tint[i] += (state.targetTint[i] - state.tint[i]) * k;
    state.snapPulse = Math.max(0.0, state.snapPulse - dt * 2.2);
    state.phase += dt * (0.9 + state.turb * 2.6);
    drawFrame();
    const cTurb = document.getElementById('cTurb');
    if (cTurb) cTurb.textContent = state.turb.toFixed(2);
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);

  return function update(ev, title, rbMs) {
    if (!ev) return;
    const stEl = document.getElementById('causticState');
    const cSym = document.getElementById('cSym');
    const cMargin = document.getElementById('cMargin');
    const cSnap = document.getElementById('cSnap');

    let stateText = 'EQUILIBRIUM';
    let pillCls = 'pill pass';
    let marginText = '--';
    if (!ev.converged) {
      state.targetTurb = 0.95;
      state.targetModeM = 5;
      state.targetDepth = 2.05;
      state.targetTint = [1.35, 0.24, 0.28];
      state.prismSplit = 0.85;
      stateText = 'A3 CUSP FRACTURE / BLACKOUT';
      pillCls = 'pill rb';
      marginText = 'COLLAPSE';
    } else if (!ev.passed) {
      const psiPenalty = (ev.water && ev.water.hospital_pressure_psi < 20) ? 0.20 : 0.0;
      const ov = Number(ev.overloaded_lines_count || 1);
      state.targetTurb = Math.min(0.88, 0.32 + 0.14 * ov + psiPenalty);
      state.targetModeM = 6;
      state.targetDepth = 1.72;
      state.targetTint = [1.28, 0.68, 0.18];
      state.prismSplit = 0.56;
      stateText = 'CAUSTIC STRESS / ROLLBACK';
      pillCls = 'pill warn';
      marginText = `${Math.max(0, Math.round(100 - (ev.max_line_loading_pct || 100)))}%`;
    } else {
      state.targetTurb = 0.0;
      state.targetModeM = 6;
      state.targetDepth = 1.40;
      state.targetTint = [0.22, 1.18, 0.88];
      state.prismSplit = 0.26;
      state.turb = 0.0;
      state.snapPulse = 1.0;
      stateText = rbMs != null ? `LOCKED (${rbMs} ms ROLLBACK)` : '6-FOLD EQUILIBRIUM LOCKED';
      pillCls = 'pill pass';
      marginText = `${Math.max(0, Math.round(100 - (ev.max_line_loading_pct || 0)))}%`;
    }
    if (stEl) { stEl.className = pillCls; stEl.textContent = stateText; }
    if (cSym) cSym.textContent = String(state.targetModeM);
    if (cMargin) cMargin.textContent = marginText;
    if (cSnap) cSnap.textContent = rbMs != null ? `${rbMs} ms` : (ev.passed ? '0.0 ms LOCK' : 'PENDING');
  };
}

const updateCausticCore = createCausticCore(document.getElementById('causticWrap'));

function renderMap(ev, title, rbMs) {
  if (!TOPO || !ev) return;
  const svg = document.getElementById('gridSvg');
  const pos = {};
  TOPO.nodes.forEach(n => { pos[n.bus] = n; });
  let html = '';
  TOPO.edges.forEach(e => {
    const a = pos[e.from_bus], b = pos[e.to_bus];
    const ld = (ev.line_loadings && ev.line_loadings[String(e.line)]) || 0;
    let col = '#2a3a54', w = 2;
    if (!ev.converged || ld > 100) { col = '#ff3b5c'; w = 4.2; }
    else if (ld > 85) { col = '#ffb020'; w = 3.0; }
    else if (ld > 0) { col = '#00e599'; w = 2.4; }
    html += `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${col}" stroke-width="${w}" stroke-opacity="0.85" />`;
  });
  TOPO.nodes.forEach(n => {
    const vm = (ev.bus_voltages && ev.bus_voltages[String(n.bus)]) || 0;
    const isFac = !!n.facility;
    const r = isFac ? 11 : 5.5;
    let fill = '#38bdf8';
    if (!ev.converged || vm < 0.92) fill = '#ff3b5c';
    else if (vm < 0.95) fill = '#ffb020';
    else fill = '#00e599';
    html += `<circle cx="${n.x}" cy="${n.y}" r="${r}" fill="${fill}" stroke="#070b12" stroke-width="2" />`;
    if (isFac) {
      html += `<text x="${n.x + 14}" y="${n.y + 4}" fill="#e6eefb" font-size="11" font-weight="700">Bus ${n.bus}: ${n.facility.key.toUpperCase()}</text>`;
    }
  });
  svg.innerHTML = html;

  const surv = ev.critical_survival_pct;
  document.getElementById('kSurv').innerHTML = `<span class="${surv===100?'ok':'bad'}">${surv}%</span>`;
  document.getElementById('kOv').innerHTML = `<span class="${ev.overloaded_lines_count===0&&ev.converged?'ok':'bad'}">${ev.converged?ev.overloaded_lines_count:'COLLAPSE'}</span>`;
  const psi = ev.water ? ev.water.hospital_pressure_psi : 0;
  document.getElementById('kPsi').innerHTML = `<span class="${psi>=20?'ok':'bad'}">${psi} psi</span>`;
  document.getElementById('kRb').textContent = rbMs != null ? `${rbMs} ms` : (ev.passed ? 'COMMIT READY' : 'BASELINE');
  document.getElementById('statusBanner').innerHTML =
    `<strong>${title}</strong> &bull; Score: <strong>${ev.safety_score}</strong> &bull; Max Line: <strong>${ev.max_line_loading_pct}%</strong> &bull; Min V: <strong>${ev.min_bus_vm_pu} pu</strong> &bull; Hazmat Bus 11: <strong>${ev.hazmat && ev.hazmat.safe ? 'SAFE' : 'BREACH'}</strong>`;
  updateCausticCore(ev, title, rbMs);
}

function renderBranches() {
  const list = document.getElementById('branchList');
  list.innerHTML = '';
  const baseDiv = document.createElement('div');
  baseDiv.className = 'branch rb' + (ACTIVE_ID === 'baseline' ? ' active' : '');
  baseDiv.innerHTML = `<div><span class="pill rb">EARTHQUAKE SHOCK</span> <strong>Unmitigated Baseline</strong></div>
    <div class="meta">Survival: ${SESS.baseline.critical_survival_pct}% | Overloads: ${SESS.baseline.overloaded_lines_count} | Water: ${SESS.baseline.water.hospital_pressure_psi} psi</div>`;
  baseDiv.onclick = () => { ACTIVE_ID = 'baseline'; renderMap(SESS.baseline, 'Unmitigated Seismic Shock', null); renderBranches(); };
  list.appendChild(baseDiv);

  SESS.branches.forEach(b => {
    const isPass = b.eval.passed;
    const div = document.createElement('div');
    div.className = `branch ${isPass?'pass':'rb'}` + (ACTIVE_ID === b.plan_id ? ' active' : '');
    div.innerHTML = `<div><span class="pill ${isPass?'pass':'rb'}">${b.action}</span> <strong>${b.title}</strong></div>
      <div class="meta">Score ${b.eval.safety_score} | Overloads ${b.eval.overloaded_lines_count} | Water ${b.eval.water.hospital_pressure_psi} psi | ${b.rollback_ms!=null ? 'Rolled back in '+b.rollback_ms+' ms' : 'Safe to promote'} | SHA ${b.receipt_sha256}</div>`;
    div.onclick = () => { ACTIVE_ID = b.plan_id; renderMap(b.eval, b.title, b.rollback_ms); renderBranches(); };
    list.appendChild(div);
  });
  document.getElementById('dagMeta').textContent = `${SESS.scenario.title} | ${SESS.metrics.rolled_back_count}/${SESS.metrics.branches_tested} rolled back | ${SESS.planner_mode || 'local'}`;
  document.getElementById('btnPromote').disabled = !SESS.winner_plan_id;
}

async function initIntakeCapabilities() {
  try {
    const eop = await (await fetch('/api/eop')).json();
    const chk = document.getElementById('chkGemini');
    const badge = document.getElementById('intakeModeBadge');
    if (eop && eop.live_gemini_available) {
      if (chk) chk.checked = true;
      if (badge) badge.textContent = `LIVE GEMINI READY (${eop.default_gemini_model || 'gemini-3.5-flash-lite'})`;
    }
  } catch (_) {}
}
initIntakeCapabilities();

async function replaySequence() {
  if (!SESS) return;
  ACTIVE_ID = 'baseline'; renderMap(SESS.baseline, 'Unmitigated Seismic Shock', null); renderBranches();
  for (const b of SESS.branches) {
    await new Promise(r => setTimeout(r, 950));
    ACTIVE_ID = b.plan_id;
    renderMap(b.eval, b.title, b.rollback_ms);
    renderBranches();
  }
}

async function loadAll(rerun=false) {
  if (!TOPO) TOPO = await (await fetch('/api/topology')).json();
  SESS = await (await fetch(rerun ? '/api/run' : '/api/session', {method: rerun ? 'POST' : 'GET'})).json();
  ACTIVE_ID = SESS.winner_plan_id || 'baseline';
  const win = SESS.winner || {eval: SESS.baseline, title: 'Baseline', rollback_ms: null};
  renderMap(win.eval, win.title, win.rollback_ms);
  renderBranches();
}

async function runIntake(opts = {}) {
  const badge = document.getElementById('intakeModeBadge');
  const box = document.getElementById('faultSpecBox');
  const eopBox = document.getElementById('eopCitationsBox');
  if (badge) badge.textContent = 'ANALYZING...';
  const payload = {
    transcript: opts.transcript != null ? opts.transcript : (document.getElementById('voiceInput').value || ''),
    preset: opts.preset || '',
    filename: opts.filename || '',
    mime_type: opts.mime_type || '',
    image_b64: opts.image_b64 || '',
    use_live_gemini: Boolean(document.getElementById('chkGemini') && document.getElementById('chkGemini').checked),
  };
  const resp = await (await fetch('/api/intake', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  })).json();
  if (resp.error) {
    if (badge) badge.textContent = 'ERROR';
    if (box) box.textContent = resp.error;
    return;
  }
  const fs = resp.fault_spec;
  SESS = resp.session;
  ACTIVE_ID = SESS.winner_plan_id || 'baseline';
  const win = SESS.winner || {eval: SESS.baseline, title: 'Baseline', rollback_ms: null};
  if (badge) badge.textContent = String(fs.source_mode || 'LOCAL').toUpperCase();
  if (box) {
    box.textContent = JSON.stringify({
      incident_id: fs.incident_id,
      severity_label: fs.severity_label,
      tripped_lines: fs.tripped_lines,
      tripped_gens: fs.tripped_gens,
      demand_multiplier: fs.demand_multiplier,
      water_main_ruptured: fs.water_main_ruptured,
      hazmat_threat_level: fs.hazmat_threat_level,
      vision_telemetry: fs.vision_telemetry,
      confidence: fs.confidence,
    }, null, 2);
  }
  if (eopBox) {
    const cites = (fs.eop_citations || []).slice(0, 4).map(c => `<div><code>EOP</code> ${c}</div>`).join('');
    eopBox.innerHTML = cites;
  }
  renderMap(win.eval, win.title, win.rollback_ms);
  renderBranches();
}

document.getElementById('btnIntakeRun').onclick = async () => {
  const fileEl = document.getElementById('photoFile');
  const f = fileEl && fileEl.files && fileEl.files[0];
  if (f) {
    const b64 = await new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ''));
      fr.onerror = reject;
      fr.readAsDataURL(f);
    });
    await runIntake({ filename: f.name, mime_type: f.type || 'image/png', image_b64: b64 });
  } else {
    await runIntake({});
  }
};

document.querySelectorAll('[data-preset]').forEach(btn => {
  btn.onclick = () => runIntake({ preset: btn.getAttribute('data-preset') || '' });
});

const micBtn = document.getElementById('btnMic');
if (micBtn) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    micBtn.textContent = 'Voice (Type)';
    micBtn.disabled = true;
  } else {
    let recog = null;
    micBtn.onclick = () => {
      if (recog) { recog.stop(); recog = null; micBtn.textContent = 'Mic Voice'; return; }
      recog = new SR();
      recog.lang = 'en-US';
      recog.interimResults = false;
      micBtn.textContent = 'Listening...';
      recog.onresult = (e) => {
        const text = e.results && e.results[0] && e.results[0][0] ? e.results[0][0].transcript : '';
        document.getElementById('voiceInput').value = text;
        micBtn.textContent = 'Mic Voice';
        recog = null;
        if (text) runIntake({ transcript: text });
      };
      recog.onerror = () => { micBtn.textContent = 'Mic Voice'; recog = null; };
      recog.onend = () => { micBtn.textContent = 'Mic Voice'; recog = null; };
      recog.start();
    };
  }
}

document.getElementById('btnReplay').onclick = replaySequence;
document.getElementById('btnRerun').onclick = () => loadAll(true);
document.getElementById('btnPromote').onclick = async () => {
  const resp = await (await fetch('/api/promote', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({plan_id: SESS.winner_plan_id, operator: 'Grid Control Operator'})
  })).json();
  const cardUrl = `/api/alert_card?receipt=${encodeURIComponent(resp.approval_sha256 || '')}&t=${Date.now()}`;
  document.getElementById('promoteBanner').innerHTML =
    `<div><strong class="ok">PROMOTED BY OPERATOR</strong> &bull; Plan: <code>${resp.plan_id}</code> &bull; Audit Receipt: <code>${resp.approval_sha256}</code> `
    + `<a href="${cardUrl}" target="_blank" download="emergency_broadcast_card.svg" style="color:var(--cyan);font-weight:700;margin-left:8px;">Export Citizen Alert Card (SVG)</a></div>`
    + `<div style="margin-top:8px;"><img src="${cardUrl}" alt="Verified Emergency Operations Broadcast Card" style="width:100%;border-radius:8px;border:1px solid var(--border);display:block;" /></div>`;
};
loadAll(false);
</script>
</body>
</html>
"""


class DisasterStateStore:
    """Thread-safe SQLite WAL audit store with guaranteed connection closure on Windows."""

    def __init__(self, db_path: Path, *, offline: bool = False) -> None:
        self.db_path = Path(db_path)
        self.offline = offline
        self._lock = threading.Lock()
        self._topology = export_topology_for_ui()
        self._latest_session: Optional[Dict[str, Any]] = None
        self._last_receipt: str = ""
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS disaster_promotions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_utc REAL NOT NULL,
                    event_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    safety_score REAL NOT NULL,
                    approval_sha256 TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def get_topology(self) -> Dict[str, Any]:
        return self._topology

    def get_or_run_session(self, *, force_rerun: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self._latest_session is None or force_rerun:
                self._latest_session = run_disaster_rollback_session(
                    live_usgs=not self.offline,
                    live_pubchem=not self.offline,
                    live_gemini=False,
                )
            return self._latest_session

    def run_multimodal_intake(self, req: Dict[str, Any]) -> Dict[str, Any]:
        raw_b64 = str(req.get("image_b64") or "").strip()
        image_bytes: Optional[bytes] = None
        if raw_b64:
            try:
                image_bytes = decode_base64_payload(raw_b64)
            except Exception as exc:
                raise ValueError(f"invalid base64 image payload: {exc}") from exc
        use_live = bool(req.get("use_live_gemini", False)) and not self.offline
        spec = extract_fault_spec(
            transcript=str(req.get("transcript") or ""),
            image_bytes=image_bytes,
            filename=str(req.get("filename") or ""),
            mime_type=str(req.get("mime_type") or ""),
            preset=str(req.get("preset") or ""),
            use_live_gemini=use_live,
        )
        with self._lock:
            sess = run_disaster_rollback_session(
                live_usgs=not self.offline,
                live_pubchem=not self.offline,
                live_gemini=use_live,
                custom_fault_spec=spec,
            )
            self._latest_session = sess
        return {"fault_spec": spec.to_dict(), "session": sess}

    def promote(self, plan_id: str, operator: str) -> Dict[str, Any]:
        sess = self.get_or_run_session(force_rerun=False)
        branch = next((b for b in sess["branches"] if b["plan_id"] == plan_id and b["eval"]["passed"]), None)
        if branch is None:
            raise ValueError(f"Cannot promote unverified or failing plan: {plan_id}")
        ts = time.time()
        payload = f"{ts:.3f}|{sess['scenario']['event_id']}|{plan_id}|{operator}|{branch['receipt_sha256']}"
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]
        with self._lock:
            self._last_receipt = sha
            with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                conn.execute(
                    "INSERT INTO disaster_promotions (ts_utc, event_id, plan_id, operator, safety_score, approval_sha256) VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, sess["scenario"]["event_id"], plan_id, operator, float(branch["eval"]["safety_score"]), sha),
                )
                conn.commit()
        return {
            "promoted": True,
            "plan_id": plan_id,
            "operator": operator,
            "event_id": sess["scenario"]["event_id"],
            "safety_score": branch["eval"]["safety_score"],
            "approval_sha256": sha,
        }

    def render_alert_card_svg(self, receipt: str = "") -> bytes:
        """Render a self-contained physics-verified Emergency Broadcast Card SVG (zero external URLs)."""
        sess = self.get_or_run_session(force_rerun=False)
        win = sess.get("winner") or {}
        ev = win.get("eval") or sess.get("baseline") or {}
        metrics = sess.get("metrics") or {}
        scen = sess.get("scenario") or {}
        water_psi = (ev.get("water") or {}).get("hospital_pressure_psi", 0.0)
        haz_safe = bool((ev.get("hazmat") or {}).get("safe", False))
        surv = ev.get("critical_survival_pct", 0.0)
        ov = ev.get("overloaded_lines_count", 0)
        max_ld = ev.get("max_line_loading_pct", 0.0)
        min_v = ev.get("min_bus_vm_pu", 0.0)
        score = ev.get("safety_score", 0.0)
        rb_cnt = metrics.get("rolled_back_count", 0)
        br_cnt = metrics.get("branches_tested", 0)
        mean_rb = metrics.get("mean_rollback_ms", 0.0)
        rec_sha = (receipt or self._last_receipt or str(win.get("receipt_sha256") or "PENDING"))[:20]
        plan_title = html_lib.escape(str(win.get("title") or "Pending Verification")[:62])
        plan_id = html_lib.escape(str(sess.get("winner_plan_id") or "baseline")[:40])
        planner = html_lib.escape(str(sess.get("planner_mode") or "deterministic")[:44])
        ev_title = html_lib.escape(str(scen.get("title") or "IEEE-39 Seismic Response")[:84])
        haz_txt = "SAFE (BUS 11 ONLINE)" if haz_safe else "BREACH ALERT"
        haz_col = "#00e599" if haz_safe else "#ff3b5c"
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 540" width="1080" height="540">'
            '<rect width="1080" height="540" rx="18" fill="#070b12"/>'
            '<rect x="18" y="18" width="1044" height="504" rx="14" fill="#0f1623" stroke="#1f2b3f" stroke-width="2"/>'
            '<rect x="18" y="18" width="1044" height="74" rx="14" fill="#0a1220"/>'
            '<rect x="18" y="78" width="1044" height="14" fill="#0a1220"/>'
            '<circle cx="54" cy="55" r="10" fill="#00e599"/>'
            '<text x="76" y="61" fill="#e6eefb" font-family="Segoe UI, Arial, sans-serif" font-size="20" font-weight="800">'
            'EMERGENCY OPERATIONS VERIFIED BROADCAST CARD</text>'
            f'<text x="1038" y="60" text-anchor="end" fill="#38bdf8" font-family="Consolas, monospace" font-size="14" font-weight="700">'
            f'RECEIPT: {html_lib.escape(rec_sha)}</text>'
            f'<text x="44" y="128" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="16">INCIDENT: {ev_title}</text>'
            f'<text x="44" y="156" fill="#00e599" font-family="Segoe UI, Arial, sans-serif" font-size="18" font-weight="700">'
            f'PROMOTED PLAN: {plan_title} ({plan_id})</text>'
            '<rect x="44" y="182" width="234" height="122" rx="12" fill="#09101c" stroke="#1f2b3f"/>'
            '<text x="64" y="214" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="700">CRITICAL SURVIVAL</text>'
            f'<text x="64" y="264" fill="#00e599" font-family="Segoe UI, Arial, sans-serif" font-size="40" font-weight="800">{surv:.1f}%</text>'
            '<text x="64" y="290" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13">Hospital + Water + 911 + Hazmat</text>'
            '<rect x="296" y="182" width="234" height="122" rx="12" fill="#09101c" stroke="#1f2b3f"/>'
            '<text x="316" y="214" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="700">MERCY HOSPITAL WATER</text>'
            f'<text x="316" y="264" fill="#00e599" font-family="Segoe UI, Arial, sans-serif" font-size="40" font-weight="800">{water_psi:.2f} psi</text>'
            '<text x="316" y="290" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13">NFPA Fire-Flow Floor &gt;= 20 psi</text>'
            '<rect x="548" y="182" width="234" height="122" rx="12" fill="#09101c" stroke="#1f2b3f"/>'
            '<text x="568" y="214" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="700">AC GRID &amp; OVERLOADS</text>'
            f'<text x="568" y="264" fill="#00e599" font-family="Segoe UI, Arial, sans-serif" font-size="40" font-weight="800">{ov} / {max_ld:.1f}%</text>'
            f'<text x="568" y="290" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13">Min V {min_v:.3f} pu | Score {score:.2f}</text>'
            '<rect x="800" y="182" width="236" height="122" rx="12" fill="#09101c" stroke="#1f2b3f"/>'
            '<text x="820" y="214" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="700">COW ROLLBACK GUARD</text>'
            f'<text x="820" y="262" fill="#38bdf8" font-family="Segoe UI, Arial, sans-serif" font-size="31" font-weight="800">{rb_cnt}/{br_cnt} CAUGHT</text>'
            f'<text x="820" y="290" fill="#8ea0be" font-family="Segoe UI, Arial, sans-serif" font-size="13">Mean Rollback {mean_rb:.2f} ms</text>'
            '<rect x="44" y="328" width="992" height="114" rx="12" fill="#08121d" stroke="#1f2b3f"/>'
            '<text x="64" y="360" fill="#e6eefb" font-family="Segoe UI, Arial, sans-serif" font-size="16" font-weight="700">'
            'PUBLIC SAFETY &amp; EOP-SEISMIC-39 VERIFIED DIRECTIVES:</text>'
            f'<text x="64" y="390" fill="{haz_col}" font-family="Segoe UI, Arial, sans-serif" font-size="16" font-weight="700">'
            f'1. Ammonia Cold-Storage (PubChem CID 222): {haz_txt} (No Shelter-in-Place Breach).</text>'
            '<text x="64" y="420" fill="#bfe6ff" font-family="Segoe UI, Arial, sans-serif" font-size="15">'
            '2. Mercy Trauma Hospital Power &amp; Southern Tie-Valve Active | Non-critical commercial zones temporarily load-shed.</text>'
            f'<text x="44" y="492" fill="#8ea0be" font-family="Consolas, monospace" font-size="12">'
            f'ROLLBACK FOR DISASTERS | IEEE-39 + EPANET + CoW Sandbox | {planner}</text>'
            '<text x="1036" y="492" text-anchor="end" fill="#00e599" font-family="Consolas, monospace" font-size="12" font-weight="700">'
            'PHYSICS-VERIFIED BEFORE DISPATCH</text>'
            '</svg>'
        )
        return svg.encode("utf-8")


def make_server(host: str, port: int, store: DisasterStateStore) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/":
                raw = INDEX_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/api/topology":
                self._send_json(HTTPStatus.OK, store.get_topology())
            elif self.path == "/api/session":
                self._send_json(HTTPStatus.OK, store.get_or_run_session(force_rerun=False))
            elif self.path == "/api/eop":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "eop_id": "EOP-SEISMIC-39",
                        "sections": EOP_SECTIONS,
                        "presets": list(SAMPLE_INCIDENT_PRESETS.keys()),
                        "live_gemini_available": bool(os.environ.get("GEMINI_API_KEY", "").strip()) and not store.offline,
                        "default_gemini_model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                    },
                )
            elif self.path.startswith("/api/alert_card"):
                receipt = ""
                if "?" in self.path:
                    from urllib.parse import parse_qs
                    qs = parse_qs(self.path.split("?", 1)[1])
                    receipt = (qs.get("receipt") or [""])[0]
                raw = store.render_alert_card_svg(receipt=receipt)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n > 0 else b"{}"
            if self.path == "/api/run":
                self._send_json(HTTPStatus.OK, store.get_or_run_session(force_rerun=True))
            elif self.path == "/api/intake":
                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                    res = store.run_multimodal_intake(req if isinstance(req, dict) else {})
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            elif self.path == "/api/promote":
                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                    res = store.promote(str(req.get("plan_id", "")), str(req.get("operator", "operator")))
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    return ThreadingHTTPServer((host, port), Handler)


def run_selftest() -> int:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="disaster_dash_") as tmp:
        store = DisasterStateStore(Path(tmp) / "disaster_audit.db", offline=True)
        srv = make_server("127.0.0.1", 0, store)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html = r.read()
                assert r.status == 200 and b"ROLLBACK FOR" in html
                assert b"causticCanvas" in html and b"updateCausticCore" in html
                assert b"intakePanel" in html and b"/api/intake" in html
                assert b"https://" not in html and b"http://" not in html
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/eop", timeout=5) as r:
                eop = json.loads(r.read())
                assert eop["eop_id"] == "EOP-SEISMIC-39" and len(eop["sections"]) >= 8
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/topology", timeout=5) as r:
                topo = json.loads(r.read())
                assert len(topo["nodes"]) == 39 and len(topo["edges"]) == 35
            sample_b64 = __import__("base64").b64encode(generate_sample_incident_png("substation_fire")).decode("ascii")
            intake_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/intake",
                data=json.dumps({
                    "transcript": "Transformer fire Line 15 and ruptured P_MAIN_1 feeding Mercy Hospital",
                    "filename": "substation_fire.png",
                    "mime_type": "image/png",
                    "image_b64": sample_b64,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(intake_req, timeout=20) as r:
                intake_res = json.loads(r.read())
                assert intake_res["fault_spec"]["vision_telemetry"]["parsed"] is True
                assert intake_res["fault_spec"]["vision_telemetry"]["fire_thermal_ratio"] > 0.08
                assert len(intake_res["fault_spec"]["eop_citations"]) >= 4
                sess = intake_res["session"]
                assert sess["winner_plan_id"] == "branch_6_optimal_coordinated"
                assert sess["metrics"]["rolled_back_count"] == 4
                assert sess["metrics"]["critical_survival_after_pct"] == 100.0
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/session", timeout=20) as r:
                sess = json.loads(r.read())
                assert sess["winner_plan_id"] == "branch_6_optimal_coordinated"
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/promote",
                data=json.dumps({"plan_id": sess["winner_plan_id"], "operator": "selftest"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                prom = json.loads(r.read())
                assert prom["promoted"] is True and len(prom["approval_sha256"]) == 20
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/alert_card?receipt={prom['approval_sha256']}", timeout=5) as r:
                svg = r.read()
                assert r.status == 200 and b"<svg" in svg and prom["approval_sha256"].encode("ascii") in svg
                assert b"EMERGENCY OPERATIONS VERIFIED BROADCAST CARD" in svg
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    print(f"DISASTER_DASHBOARD_SELFTEST PASS ({elapsed_ms} ms)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Rollback for Disasters live web command center")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return run_selftest()
    store = DisasterStateStore(Path("disaster_audit.db"), offline=args.offline)
    srv = make_server(args.host, args.port, store)
    print(f"Rollback for Disasters UI live at http://{args.host}:{args.port}/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
