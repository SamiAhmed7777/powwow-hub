// QR codes: render a pass code and read one with the camera.
//
// A pass code carries only a public identifier (contestant number, campsite
// code, vendor code or drum group code). It never contains a secret: showing
// it proves nothing by itself.

import { qrcode } from '../vendor/qrcode.mjs';

const NS = 'http://www.w3.org/2000/svg';
// The grammar of core.parse_qr on the server, in the same characters: plain
// ASCII, with spaces, tabs and line breaks forgiven at the two ends.
const EDGES = /^[ \t\r\n\f\v]+|[ \t\r\n\f\v]+$/g;
const ASCII = /^[\x00-\x7f]*$/;
const PAYLOAD = /^(?:PWH|PWH1)-(D|C|V|G)-([1-9][0-9]{0,5}|[A-Z2-9]{6})$/i;
const NUMBER = /^[0-9]+$/;
const CODE = /^[A-Z2-9]{6}$/;
// A phone's camera app opens a scanned code as a link: <origin>/#/staffcheckin?s=<payload>
const LINKED = /^[a-z][a-z0-9+.-]*:\/\/[^\s#]*#\/(?:staffcheckin|staffcamps|staffvendors|staffdrums)\?s=([A-Za-z0-9-]{1,40})$/i;
const KIND = { D: 'dancer', C: 'campsite', V: 'vendor', G: 'drum_group' };

const rawDancer = (number) => `PWH1-D-${number}`;
const rawCampsite = (code) => `PWH1-C-${code}`;
const rawVendor = (code) => `PWH1-V-${code}`;
const rawDrumGroup = (code) => `PWH1-G-${code}`;

// What goes inside a pass's QR code: a link when the app is served over the
// web (the camera opens the matching staff page), the bare code otherwise.
function passCode(raw, page) {
  if (!/^https?:$/.test(window.location.protocol)) return raw;
  return `${window.location.origin}${window.location.pathname}#/${page}?s=${raw}`;
}

export const dancerPayload = (number) => passCode(rawDancer(number), 'staffcheckin');
export const campsitePayload = (code) => passCode(rawCampsite(code), 'staffcamps');
export const vendorPayload = (code) => passCode(rawVendor(code), 'staffvendors');
export const drumGroupPayload = (code) => passCode(rawDrumGroup(code), 'staffdrums');

// The payload part mirrors core.parse_qr on the server; unwrapping the link
// form is client-only. Returns null for anything that is not a pass code.
// The kind letter is what tells a code from a contestant number, so a code
// made of digits only is still a code.
export function parseQr(text) {
  if (typeof text !== 'string') return null;
  let raw = text.replace(EDGES, '');
  if (!ASCII.test(raw)) return null;
  const linked = LINKED.exec(raw);
  if (linked) raw = linked[1];
  const m = PAYLOAD.exec(raw);
  if (!m) return null;
  const kind = KIND[m[1].toUpperCase()];
  const ident = m[2].toUpperCase();
  if (kind === 'dancer') return NUMBER.test(ident) ? { kind, number: Number(ident) } : null;
  return CODE.test(ident) ? { kind, code: ident } : null;
}

export function qrSvg(text, size = 200) {
  const qr = qrcode(0, 'M');
  qr.addData(text);
  qr.make();
  const count = qr.getModuleCount();
  const margin = 2;
  const total = count + margin * 2;
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${total} ${total}`);
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('shape-rendering', 'crispEdges');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', 'QR code');
  const paper = document.createElementNS(NS, 'rect');
  paper.setAttribute('width', total);
  paper.setAttribute('height', total);
  paper.setAttribute('fill', '#ffffff');
  svg.appendChild(paper);
  let d = '';
  for (let r = 0; r < count; r++) {
    for (let c = 0; c < count; c++) {
      if (qr.isDark(r, c)) d += `M${c + margin} ${r + margin}h1v1h-1z`;
    }
  }
  const path = document.createElementNS(NS, 'path');
  path.setAttribute('d', d);
  path.setAttribute('fill', '#000000');
  svg.appendChild(path);
  return svg;
}

// Fill every <div data-qr="..."> placeholder in a rendered view. The root
// itself counts when it carries the attribute, so a view can redraw one box by
// handing mountQr that box rather than its whole page.
export function mountQr(root) {
  const slots = root.querySelectorAll('[data-qr]');
  const all = root.matches && root.matches('[data-qr]') ? [root, ...slots] : slots;
  for (const slot of all) {
    slot.textContent = '';
    try {
      slot.appendChild(qrSvg(slot.dataset.qr, Number(slot.dataset.qrSize) || 200));
    } catch {
      slot.textContent = 'QR code unavailable';
    }
  }
}

export const canScan = () =>
  typeof window !== 'undefined' && 'BarcodeDetector' in window && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);

export function cameraMessage(err) {
  if (err && err.name === 'NotAllowedError') return 'Camera access was denied. Type the contestant number instead.';
  if (err && err.name === 'NotFoundError') return 'No camera was found on this device.';
  return 'This device cannot scan codes in the browser. Type the contestant number instead.';
}

// Camera reader built on BarcodeDetector where the browser has one.
export function createScanner() {
  let stream = null;
  let frame = 0;
  let active = false;

  function stop() {
    active = false;
    cancelAnimationFrame(frame);
    if (stream) {
      stream.getTracks().forEach((track) => track.stop());
      stream = null;
    }
  }

  async function start(video, onResult, onError) {
    stop();
    if (!canScan()) {
      onError(new Error('unsupported'));
      return;
    }
    active = true;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: 'environment', width: { ideal: 1280 }, height: { ideal: 720 } },
      });
      video.srcObject = stream;
      await video.play();
      const detector = new window.BarcodeDetector({ formats: ['qr_code'] });
      const tick = async () => {
        if (!active) return;
        try {
          const found = await detector.detect(video);
          if (found.length) {
            const hit = parseQr(found[0].rawValue);
            if (hit) {
              stop();
              onResult(hit);
              return;
            }
          }
        } catch {
          // A single unreadable frame is not an error; try the next one.
        }
        frame = requestAnimationFrame(tick);
      };
      frame = requestAnimationFrame(tick);
    } catch (err) {
      stop();
      onError(err);
    }
  }

  return { start, stop };
}
