const PixelState = {
  labels: {working: 'Working', needs_you: 'Needs you', ready: 'Reply ready', idle: 'Idle',
    stopped: 'Stopped', failed: 'Error', unknown: 'Status unknown', offline: 'Offline',
    unresolved: 'Identity unresolved', terminal: 'Terminal'},
  status(pane, connected = true) {
    if (!connected) return 'offline';
    if (!pane.agent || !pane.thread_id) return ['codex', 'claude'].includes(pane.command) ? 'unresolved' : 'terminal';
    const state = pane.activity?.state ?? pane.state;
    return Object.hasOwn(this.labels, state) && !['offline', 'terminal', 'unresolved'].includes(state) ? state : 'unknown';
  },
  matches(state, target) {
    return !!target?.identity && !!state?.tabs.some(tab => tab.id === target.tab &&
      tab.panes.some(pane => pane.id === target.pane && pane.identity === target.identity));
  },
  seats(state, order) {
    const records = [];
    for (const tab of state.tabs) for (const pane of tab.panes) {
      const key = JSON.stringify([tab.workspace_id || tab.id, pane.id]);
      if (!order.has(key)) order.set(key, order.size);
      records.push({key, slot: order.get(key), tab, pane});
    }
    return records.sort((a, b) => a.slot - b.slot);
  },
  hue(identity) {
    let hash = 0;
    for (const char of identity || '') hash = (Math.imul(hash, 31) + char.charCodeAt(0)) | 0;
    return Math.abs(hash) % 360;
  }
};

class PixelWorkspace {
  constructor(element, toggle, {select, focusMessage}) {
    this.element = element;
    this.toggle = toggle;
    this.select = select;
    this.focusMessage = focusMessage;
    this.order = new Map();
    this.rooms = new Map();
    this.stations = new Map();
    this.connected = false;
    this.filter = 'all';
    this.query = '';
    element.innerHTML = `
      <header class="pixel-header">
        <div class="pixel-brand"><span class="pixel-logo" aria-hidden="true">j<span>·</span></span><div><h1>Jev<span> / room</span></h1><p class="pixel-total">Workspace</p></div></div>
        <span id="pixel-connection" role="status">Connecting</span>
      </header>
      <div class="pixel-toolbar">
        <label class="pixel-search"><span aria-hidden="true">⌕</span><input id="pixel-search" type="search" placeholder="Find a session…" aria-label="Find a session"><kbd>/</kbd></label>
        <div class="pixel-filters" role="group" aria-label="Highlight sessions">
          <button type="button" data-filter="all" aria-pressed="true">All <span>0</span></button>
          <button type="button" data-filter="working" aria-pressed="false">Working <span>0</span></button>
          <button type="button" data-filter="attention" aria-pressed="false">Attention <span>0</span></button>
        </div>
      </div>
      <p id="pixel-message" role="status"></p>
      <div class="pixel-world" tabindex="0" aria-label="Session room">
        <div class="pixel-room-list"></div>
        <p class="pixel-empty">Waiting for your workspace…</p>
        <div class="pixel-lounge" aria-hidden="true"><span class="pixel-plant"></span><span class="pixel-rug"></span><span class="pixel-sofa"></span><span class="pixel-plant"></span></div>
      </div>
      <footer class="pixel-footer"><span class="pixel-selected">Choose a character to talk</span><button type="button" class="pixel-message-button" disabled>Message <span aria-hidden="true">↗</span></button></footer>`;
    element.querySelector('#pixel-search').addEventListener('input', event => {
      this.query = event.target.value.toLocaleLowerCase().trim();
      this.highlight();
    });
    for (const button of element.querySelectorAll('[data-filter]')) button.onclick = () => {
      this.filter = button.dataset.filter;
      this.highlight();
    };
    element.querySelector('.pixel-message-button').onclick = focusMessage;
    toggle.onclick = () => this.setOpen(!this.open);
    window.addEventListener('popstate', () => this.setOpen(new URLSearchParams(location.search).get('view') === 'pixel', false));
    document.addEventListener('keydown', event => {
      if (this.open && event.key === '/' && !event.ctrlKey && !event.metaKey &&
          !event.target.closest('input, textarea, [contenteditable], .terminal')) {
        event.preventDefault();
        element.querySelector('#pixel-search').focus();
      }
    });
    this.setOpen(new URLSearchParams(location.search).get('view') === 'pixel', false);
  }

  setOpen(open, updateURL = true) {
    this.open = open;
    this.element.hidden = !open;
    document.getElementById('app').classList.toggle('pixel-mode', open);
    this.toggle.textContent = open ? 'Desk' : 'Room';
    this.toggle.setAttribute('aria-pressed', String(open));
    this.toggle.title = open ? 'Focus on the selected conversation' : 'Open the pixel room';
    if (updateURL) {
      const url = new URL(location.href);
      if (open) url.searchParams.set('view', 'pixel');
      else url.searchParams.delete('view');
      history.replaceState(null, '', url);
    }
  }

  offline() {
    this.connected = false;
    this.render();
  }

  update(state, fresh = false) {
    this.state = state;
    if (fresh) this.connected = true;
    this.render();
  }

  choose(target) {
    if (!this.connected || !PixelState.matches(this.state, target)) {
      this.element.querySelector('#pixel-message').textContent = 'That session changed. Choose its current character.';
      return;
    }
    this.element.querySelector('#pixel-message').textContent = '';
    this.select(target.tab, target.pane);
  }

  station(record) {
    const {tab, pane, key, slot} = record;
    const target = {tab: tab.id, pane: pane.id, identity: pane.identity};
    let button = this.stations.get(key);
    if (button && button.dataset.identity !== pane.identity) {
      button.remove();
      this.stations.delete(key);
      button = null;
    }
    if (!button) {
      button = document.createElement('button');
      button.type = 'button';
      button.className = 'pixel-station';
      button.dataset.identity = pane.identity;
      button.dataset.tab = tab.id;
      button.dataset.pane = pane.id;
      button.style.setProperty('--shirt', `hsl(${PixelState.hue(pane.identity)} 48% 65%)`);
      button.innerHTML = `<span class="pixel-seat">${String(slot + 1).padStart(2, '0')}</span><span class="pixel-signal" aria-hidden="true"></span>
        <svg class="pixel-scene" viewBox="0 0 96 68" aria-hidden="true" shape-rendering="crispEdges">
          <path fill="#152827" d="M7 16h82v30H7zM12 46h7v6h-7zm65 0h7v6h-7z"/>
          <path fill="#886950" d="M9 14h78v25H9z"/><path fill="#bb9571" d="M9 14h78v4H9z"/><path fill="#644d40" d="M9 39h78v5H9z"/>
          <path fill="#293c3c" d="M27 2h35v23H27zM39 25h11v4H39z"/><path class="pixel-screen" d="M30 5h29v16H30z"/>
          <path class="pixel-code" fill="#d1efdc" d="M33 8h9v2h-9zm0 4h18v2H33zm0 4h13v2H33z"/>
          <path fill="#d5bea0" d="M29 30h29v5H29z"/><path fill="#8b8577" d="M32 31h22v2H32z"/>
          <path fill="#e2be87" d="M70 23h8v9h-8zM78 25h3v5h-3z"/><path fill="#635744" d="M71 23h6v2h-6z"/>
          <path fill="#243f3a" d="M33 45h29v18H33zM37 63h21v3H37z"/>
          <g class="pixel-person"><path fill="#172928" d="M37 58h8v9h-8zm14 0h8v9h-8z"/>
            <path fill="var(--shirt)" d="M35 43h25v17H35zM31 44h4v10h-4zm29 0h4v10h-4z"/>
            <path fill="#e7b38b" d="M38 28h19v17H38zM34 34h4v8h-4zm23 0h4v8h-4z"/>
            <path fill="#49372f" d="M38 25h19v7H38zM35 28h5v9h-5zm18 1h7v8h-7z"/>
            <path fill="#243330" d="M40 36h3v3h-3zm12 0h3v3h-3z"/><path fill="#bb7f6c" d="M45 42h6v2h-6z"/>
            <path class="pixel-hands" fill="#e7b38b" d="M31 48h4v6h-4zm29 0h4v6h-4z"/>
          </g>
          <path class="pixel-paper" fill="#f2e7bb" d="M67 5h14v12H67z"/><path class="pixel-paper" fill="#bc9a66" d="M69 7h10v2H69zm0 4h7v2h-7z"/>
        </svg><span class="pixel-name"></span><span class="pixel-status"></span><span class="pixel-provider"></span>`;
      button.onclick = () => this.choose(target);
      button.addEventListener('keydown', event => {
        if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const buttons = [...this.element.querySelectorAll('.pixel-station:not(:disabled)')];
        const index = buttons.indexOf(button);
        let next = index;
        if (event.key === 'Home') next = 0;
        else if (event.key === 'End') next = buttons.length - 1;
        else if (event.key === 'ArrowLeft') next--;
        else if (event.key === 'ArrowRight') next++;
        else {
          const box = button.getBoundingClientRect();
          const below = event.key === 'ArrowDown';
          const candidates = buttons.map((node, i) => ({i, box: node.getBoundingClientRect()}))
            .filter(item => below ? item.box.top > box.top + 5 : item.box.top < box.top - 5)
            .sort((a, b) => (Math.abs(a.box.top - box.top) + Math.abs(a.box.left - box.left)) -
              (Math.abs(b.box.top - box.top) + Math.abs(b.box.left - box.left)));
          next = candidates[0]?.i ?? index;
        }
        buttons[Math.max(0, Math.min(buttons.length - 1, next))]?.focus();
      });
      this.stations.set(key, button);
    }
    const status = PixelState.status(pane, this.connected);
    const name = tab.name + (tab.panes.length > 1 ? ` · ${pane.number}` : '');
    const provider = pane.agent && pane.thread_id ? (pane.provider || pane.command) : pane.command;
    button.dataset.status = status;
    button.dataset.search = `${name} ${tab.group || ''} ${provider}`.toLocaleLowerCase();
    button.disabled = !this.connected;
    button.setAttribute('aria-pressed', String(tab.id === this.state.selected && pane.id === this.state.selected_pane));
    button.setAttribute('aria-label', `${name}, ${PixelState.labels[status]}, ${provider}`);
    button.title = `${name} · ${PixelState.labels[status]}` + (pane.activity?.reason ? `\n${pane.activity.reason}` : '');
    button.querySelector('.pixel-name').textContent = name;
    button.querySelector('.pixel-status').textContent = PixelState.labels[status];
    button.querySelector('.pixel-provider').textContent = provider;
    button.querySelector('.pixel-signal').textContent = {working: '···', needs_you: '!', ready: '↗', idle: 'z', stopped: 'Ⅱ', failed: '×', unknown: '?', offline: '?', unresolved: '?', terminal: '>_'}[status];
    return button;
  }

  render() {
    const connection = this.element.querySelector('#pixel-connection');
    connection.textContent = this.connected ? 'Live workspace' : this.state ? 'Offline · last view' : 'Connecting';
    this.element.dataset.connected = String(this.connected);
    if (!this.state) return;
    const records = PixelState.seats(this.state, this.order);
    this.element.dataset.dense = String(records.length > 9);
    const groups = this.state.groups?.length ? this.state.groups :
      [...new Set(this.state.tabs.map(tab => tab.group))].map(name => ({id: name, name}));
    this.element.querySelector('.pixel-total').textContent = `${records.length} sessions · ${groups.length} rooms`;
    const currentKeys = new Set(records.map(record => record.key));
    for (const [key, button] of this.stations) if (!currentKeys.has(key)) {
      button.remove();
      this.stations.delete(key);
    }
    for (const [id, room] of this.rooms) if (!groups.some(group => group.id === id)) {
      room.remove();
      this.rooms.delete(id);
    }
    for (const group of groups) {
      let room = this.rooms.get(group.id);
      if (!room) {
        room = document.createElement('section');
        room.className = 'pixel-zone';
        room.innerHTML = '<header><span class="pixel-zone-marker" aria-hidden="true"></span><h2></h2><span class="pixel-zone-count"></span><span class="pixel-window" aria-hidden="true"></span></header><div class="pixel-desks"></div>';
        this.rooms.set(group.id, room);
        this.element.querySelector('.pixel-room-list').append(room);
      }
      room.querySelector('h2').textContent = group.name;
      const occupants = records.filter(({tab}) => tab.group_id === group.id || (!tab.group_id && tab.group === group.name));
      room.querySelector('.pixel-zone-count').textContent = `${occupants.length} ${occupants.length === 1 ? 'desk' : 'desks'}`;
      const desks = room.querySelector('.pixel-desks');
      desks.style.setProperty('--desk-columns', occupants.length > 6 ? 4 : 3);
      for (const record of occupants) {
        const button = this.station(record);
        if (button.parentNode !== desks) {
          const next = [...desks.children].find(item => Number(item.style.order) > record.slot);
          desks.insertBefore(button, next || null);
        }
        button.style.order = record.slot;
      }
      room.hidden = !occupants.length;
    }
    const counts = {all: records.length, working: 0, attention: 0};
    for (const {pane} of records) {
      const status = PixelState.status(pane, this.connected);
      if (status === 'working') counts.working++;
      if (['ready', 'needs_you', 'failed', 'stopped'].includes(status)) counts.attention++;
    }
    for (const button of this.element.querySelectorAll('[data-filter]')) button.querySelector('span').textContent = counts[button.dataset.filter];
    const empty = this.element.querySelector('.pixel-empty');
    empty.hidden = !!records.length;
    empty.textContent = 'No sessions in this workspace.';
    const selected = records.find(({tab, pane}) => tab.id === this.state.selected && pane.id === this.state.selected_pane);
    this.element.querySelector('.pixel-selected').textContent = selected ? `${selected.tab.name} · ${PixelState.labels[PixelState.status(selected.pane, this.connected)]}` : 'Choose a character to talk';
    this.element.querySelector('.pixel-message-button').disabled = !this.connected || !selected;
    this.highlight();
  }

  highlight() {
    let matches = 0;
    for (const button of this.stations.values()) {
      const match = button.dataset.search.includes(this.query) && (this.filter === 'all' ||
        (this.filter === 'working' ? button.dataset.status === 'working' : ['ready', 'needs_you', 'failed', 'stopped'].includes(button.dataset.status)));
      button.classList.toggle('pixel-dimmed', !match);
      if (match) matches++;
    }
    for (const button of this.element.querySelectorAll('[data-filter]')) button.setAttribute('aria-pressed', String(button.dataset.filter === this.filter));
    this.element.querySelector('#pixel-search').setAttribute('aria-description', `${matches} matching sessions`);
  }
}

if (typeof module !== 'undefined') module.exports = {PixelState};
