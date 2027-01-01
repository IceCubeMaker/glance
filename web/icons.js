const ICONS = {
  explore: '<circle cx="10.5" cy="10.5" r="6"/><path d="M15 15l5.5 5.5"/>',
  write: '<path d="M4 20l1-4.5L16 4.5l3.5 3.5L8.5 19z"/><path d="M14 7l3 3"/>',
  "write-new":
    '<path d="M13 3H6v18h7"/><path d="M13 3l5 5v4"/><path d="M18 15v6M15 18h6"/>',
  move: '<path d="M9 3H4.5v9H9"/><path d="M9 3l2.5 2.5V7"/><path d="M13 12h7.5M17.5 9l3 3-3 3"/><path d="M14 21h5.5v-5"/>',
  web: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.8 2.6 4 5.6 4 9s-1.2 6.4-4 9M12 3c-2.8 2.6-4 5.6-4 9s1.2 6.4 4 9"/>',
  run: '<rect x="3" y="4.5" width="18" height="15" rx="2"/><path d="M7 9.5l3 2.5-3 2.5M12.5 15H17"/>',
  rebuild:
    '<path d="M20 12a8 8 0 0 1-14 5.3M4 12a8 8 0 0 1 14-5.3"/><path d="M18 2.5v4.2h-4.2M6 21.5v-4.2h4.2"/><circle cx="12" cy="12" r="2.5"/>',
  download: '<path d="M12 3v11.5M7.5 10l4.5 4.5 4.5-4.5M4 16.5V20h16v-3.5"/>',
  test: '<path d="M9 3h6M10 3v6.5L5 19a1.5 1.5 0 0 0 1.3 2h11.4a1.5 1.5 0 0 0 1.3-2L14 9.5V3"/><path d="M7.3 15h9.4"/>',
  review:
    '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  plan: '<path d="M12 21.5s-7-6-7-11.5a7 7 0 0 1 14 0c0 5.5-7 11.5-7 11.5z"/><circle cx="12" cy="10" r="2.5"/>',
  delegate:
    '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 7v10M18 10v1.5a4 4 0 0 1-4 4H6.5"/>',
  commit: '<circle cx="12" cy="12" r="3.5"/><path d="M2 12h6.5M15.5 12H22"/>',
  "wait-model":
    '<circle class="d1" cx="5.5" cy="12" r="1.8" fill="currentColor"/><circle class="d2" cx="12" cy="12" r="1.8" fill="currentColor"/><circle class="d3" cx="18.5" cy="12" r="1.8" fill="currentColor"/>',
  "wait-command":
    '<path d="M6 3h12M6 21h12"/><path d="M7.5 3c0 4.5 9 5.5 9 9s-9 4.5-9 9M16.5 3c0 4.5-9 5.5-9 9s9 4.5 9 9"/>',
  "wait-user":
    '<path d="M8 13.5V6a1.5 1.5 0 0 1 3 0v5M11 5a1.5 1.5 0 0 1 3 0v6M14 6.5a1.5 1.5 0 0 1 3 0V11.5M17 9a1.5 1.5 0 0 1 3 0v5a7 7 0 0 1-7 7h-.5a7 7 0 0 1-5.6-2.8L3.8 15.4a1.5 1.5 0 0 1 2.4-1.8L8 15.5"/>',
  gate: '<path d="M3 21h18M6 21V3.5h9.5V21"/><path d="M15.5 4.5l3.5 1.5v15"/><circle cx="12.5" cy="12.5" r=".9" fill="currentColor"/>',
  error: '<path d="M12 3.5l9.5 17h-19z"/><path d="M12 10v5M12 17.8v.1"/>',
  loop: '<path d="M17 2.5l3 3-3 3M4 11.5v-2a4 4 0 0 1 4-4h12M7 21.5l-3-3 3-3M20 12.5v2a4 4 0 0 1-4 4H4"/>',
  say: '<path d="M4 5h16v11H9.5L5 20v-4H4z"/>',
  think:
    '<path d="M7 15a4 4 0 0 1-.5-8 5 5 0 0 1 9.5-1.5A4 4 0 0 1 18 13.5 3.5 3.5 0 0 1 15 15z"/><circle cx="7" cy="19" r="1.5"/><circle cx="4" cy="21.5" r=".8"/>',
  done: '<circle cx="12" cy="12" r="9"/><path d="M8 12.3l2.8 2.8L16.3 9"/>',
  start: '<path d="M7 4.5l12.5 7.5L7 19.5z"/>',
  "wait-host":
    '<rect x="4" y="3" width="16" height="7" rx="1.5"/><rect x="4" y="14" width="16" height="7" rx="1.5"/><path d="M8 6.5h.01M8 17.5h.01"/>',
  claim: '<circle cx="8" cy="12" r="4"/><path d="M12 12h9M18 12v3M21 12v2"/>',
  compact: '<path d="M4 4h16M4 20h16M8 8l4 4 4-4M8 16l4-4 4 4"/>',
  sleep: '<path d="M7 5.5h10L7 18.5h10"/>',
  trigger: '<path d="M13 2.5L4.5 13.5H11l-1 8 8.5-11H12z"/>',
  file: '<path d="M14 3H6v18h12V7z"/><path d="M14 3v4h4"/>',
  folder:
    '<path d="M3 6.5a1.5 1.5 0 0 1 1.5-1.5h4.3l2 2.2h8.7A1.5 1.5 0 0 1 21 8.7v9.8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5z"/>',
  access:
    '<circle cx="8" cy="15.5" r="4.5"/><path d="M11.3 12.2L20 3.5M16 7.5l3 3"/>',
  tasks:
    '<path d="M10 6h10M10 12h10M10 18h10M3.5 6l1.3 1.3L7.5 4.6M3.5 12l1.3 1.3 2.7-2.7M3.5 18l1.3 1.3 2.7-2.7"/>',
  up: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  pc: '<rect x="3" y="4" width="18" height="12" rx="1.5"/><path d="M8.5 20h7M12 16v4"/>',
  server:
    '<rect x="4" y="3" width="16" height="7" rx="1.5"/><rect x="4" y="14" width="16" height="7" rx="1.5"/><path d="M8 6.5h.01M8 17.5h.01"/>',
  router:
    '<rect x="3" y="13" width="18" height="7" rx="1.5"/><path d="M7 16.5h.01M11 16.5h.01M17 13V9M14 7.2a4 4 0 0 1 6 0M12 5a7 7 0 0 1 10 0"/>',
  lan: '<rect x="9" y="3" width="6" height="5" rx="1"/><rect x="3" y="16" width="6" height="5" rx="1"/><rect x="15" y="16" width="6" height="5" rx="1"/><path d="M12 8v4M6 16v-4h12v4"/>',
  phone:
    '<rect x="6.5" y="2.5" width="11" height="19" rx="2"/><path d="M11 18.5h2"/>',
  printer:
    '<path d="M7 8V3h10v5"/><rect x="3" y="8" width="18" height="8" rx="1.5"/><path d="M7 13h10v8H7z"/>',
  bluetooth: '<path d="M7 7l10 10-5 4V3l5 4L7 17"/>',
  usb: '<path d="M12 21V4M9 6.5l3-3.5 3 3.5M12 17l-5-3v-3M12 14l5-3V9"/><circle cx="7" cy="10" r="1.4"/><rect x="15.6" y="6.6" width="2.8" height="2.8"/>',
  drive:
    '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 14h.01M11 14h6"/>',
  repo: '<path d="M6 3.5h12v14H7.5A1.5 1.5 0 0 0 6 19z"/><path d="M6 19a1.5 1.5 0 0 0 1.5 1.5H18M9.5 7.5h5"/>',
  org: '<rect x="9" y="2.5" width="6" height="5" rx="1"/><rect x="2.5" y="16.5" width="6" height="5" rx="1"/><rect x="15.5" y="16.5" width="6" height="5" rx="1"/><path d="M12 7.5V12M5.5 16.5V12h13v4.5"/>',
  agent:
    '<circle cx="12" cy="8" r="3.6"/><path d="M4.8 20.5a7.2 7.2 0 0 1 14.4 0"/>',
};
ICONS.ask = ICONS["wait-user"];

function iconSvg(name, cls = "") {
  return `<svg class="ic ${cls}" viewBox="0 0 24 24"><use href="#i-${name}"/></svg>`;
}

(() => {
  const host = document.createElement("div");
  host.innerHTML = `<svg width="0" height="0" style="position:absolute" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><defs>${Object.entries(
    ICONS,
  )
    .map(([k, v]) => `<symbol id="i-${k}" viewBox="0 0 24 24">${v}</symbol>`)
    .join("")}</defs></svg>`;
  document.body.prepend(host.firstChild);
})();
