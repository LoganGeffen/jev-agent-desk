const workspaceTargetKey = target => target ? JSON.stringify([target.tab, target.pane, target.identity]) : '';
const workspaceClone = value => value == null ? value : JSON.parse(JSON.stringify(value));

class SessionPane {
  constructor(desk, index, saved) {
    this.desk = desk;
    this.index = index;
    this.saved = saved;
    this.histories = new Map();
    this.root = document.getElementById('session-template').content.firstElementChild.cloneNode(true);
    this.root.dataset.slot = index;
    this.root.setAttribute('aria-label', `Session pane ${index + 1}`);
    this.find = selector => this.root.querySelector(selector);
    document.getElementById('sessions').append(this.root);
    this.visual = new VisualWorkspace(this.find('.pane-visual'), this.find('.new-visual'), {
      idPrefix: `session-${index}`, storageKey: `jev-workspace-visual-${index}`, pinRevisions: true, alwaysOpen: true,
      clientId: desk.clientId + '-' + index,
      onReference: () => { if (this.visual) this.renderComposer(); },
      selectPane: (tab, pane) => this.choose(desk.targets().find(target => target.tab === tab && target.pane === pane)),
    });
    this.expandOutput = document.createElement('button');
    this.expandOutput.type = 'button'; this.expandOutput.className = 'expand-output';
    this.expandOutput.onclick = () => {
      if (!this.record) return;
      this.record.outputExpanded = !this.record.outputExpanded;
      desk.persist(); this.renderComposer();
    };
    this.visual.find('.reader-mode').append(this.expandOutput);
    this.root.addEventListener('pointerdown', () => desk.select(this));
    this.root.addEventListener('focusin', () => desk.select(this));
    this.find('.session-picker').onchange = event => this.choose(JSON.parse(event.target.value));
    this.find('.pane-draft').oninput = event => {
      if (!this.record) return;
      if (!this.record.draftTarget) {
        this.record.draftTarget = workspaceClone(this.saved.target);
        this.record.reference = workspaceClone(this.visual.reference());
      }
      this.record.draft = event.target.value;
      desk.persist(); this.renderComposer();
    };
    this.find('.pane-composer').onsubmit = event => { event.preventDefault(); this.send(); };
    this.find('.ask-selection').onclick = async () => {
      const target = workspaceClone(this.saved.target), record = this.record;
      try {
        const reference = await this.visual.captureSelection();
        if (record !== this.record || workspaceTargetKey(target) !== workspaceTargetKey(this.saved.target)) return;
        if (!reference?.selection) throw new Error('Select text or an element in the creation first.');
        if (record.draftTarget && workspaceTargetKey(record.draftTarget) !== workspaceTargetKey(target)) throw new Error('Review the held recipient before selecting context.');
        record.draftTarget ||= target;
        record.reference = reference;
        desk.persist(); this.renderComposer(); this.find('.pane-draft').focus();
      } catch (error) { this.status(error.message); }
    };
    this.find('.clear-selection').onclick = () => {
      if (this.record?.reference) delete this.record.reference.selection;
      desk.persist(); this.renderComposer();
    };
    this.find('.new-message').onclick = () => {
      if (!this.record || !this.record.attempt || this.record.attempt.state === 'pending') return;
      this.record.previousAttempt = this.record.attempt;
      delete this.record.attempt;
      this.record.draft = ''; this.record.draftTarget = null; this.record.reference = null;
      this.record.status = 'New message. The previous uncertain input was not resent.';
      this.find('.pane-draft').value = ''; desk.persist(); this.renderComposer();
    };
    this.find('.review-target').onclick = () => {
      const current = this.currentTarget();
      if (!current) return;
      // Reviewing a replacement starts an empty composer; the original draft remains on its captured identity.
      this.choose(current);
    };
    this.root.addEventListener('desk-open-output', async event => {
      const {target, receipt} = event.detail;
      if (workspaceTargetKey(target) !== workspaceTargetKey(this.saved.target)) return;
      await this.visual.refresh(true);
      if (workspaceTargetKey(target) !== workspaceTargetKey(this.saved.target) || this.visual.workspace?.workspace_id !== receipt.workspace_id) return;
      Object.assign(this.visual.choice(), {creation: receipt.creation_id, version: receipt.version_id});
      this.visual.setMode('creations'); this.visual.renderOpen(); this.visual.savePreferences();
    });
  }

  currentTarget() {
    return this.desk.targets().find(target => target.tab === this.saved.target?.tab && target.pane === this.saved.target?.pane);
  }

  valid(target = this.saved.target) {
    return this.desk.online && this.desk.targets().some(item => workspaceTargetKey(item) === workspaceTargetKey(target));
  }

  choose(target) {
    if (!target) return;
    this.saved.target = workspaceClone(target);
    this.bind(); this.desk.persist(); this.update();
  }

  bind() {
    const key = workspaceTargetKey(this.saved.target);
    this.saved.sessions ||= {};
    this.record = this.saved.sessions[key] ||= {draft: '', draftTarget: null, reference: null};
    this.find('.pane-draft').value = this.record.draft || '';
    let entry = this.histories.get(key);
    if (!entry) {
      const element = document.createElement('div'); element.className = 'history-view'; element.tabIndex = 0; element.setAttribute('aria-label', 'Conversation history');
      const record = this.record;
      const history = new ConversationHistory(element, async (path, body) => {
        const result = await this.desk.post(path, body);
        if (path === '/api/history' && !history.loaded && record.scroll !== undefined) {
          entry.restoring = true;
          requestAnimationFrame(() => { element.scrollTop = record.scroll; entry.restoring = false; });
        }
        return result;
      });
      entry = {element, history}; this.histories.set(key, entry);
      element.addEventListener('scroll', () => { if (!entry.restoring && history.loaded) { record.scroll = element.scrollTop; this.desk.persist(); } }, {passive: true});
    }
    const column = this.find('.conversation-column');
    if (entry.element.parentElement !== column) column.replaceChildren(entry.element);
    this.history = entry.history;
    this.renderComposer();
  }

  update() {
    const targets = this.desk.targets();
    const heldDrafts = Object.entries(this.saved.sessions || {}).filter(([key, record]) => record.draft && !targets.some(target => workspaceTargetKey(target) === key)).map(([key]) => { const [tab,pane,identity] = JSON.parse(key); return {tab,pane,identity}; });
    const signature = JSON.stringify([targets, heldDrafts]);
    const picker = this.find('.session-picker');
    if (picker.dataset.signature !== signature || picker.dataset.target !== workspaceTargetKey(this.saved.target)) {
      const options = targets.map(target => new Option(this.desk.label(target), JSON.stringify(target)));
      for (const target of heldDrafts) if (workspaceTargetKey(target) !== workspaceTargetKey(this.saved.target)) options.push(new Option('Held draft · ' + this.desk.label(target), JSON.stringify(target)));
      if (this.saved.target && !targets.some(target => workspaceTargetKey(target) === workspaceTargetKey(this.saved.target))) options.unshift(new Option('Held · ' + this.desk.label(this.saved.target), JSON.stringify(this.saved.target)));
      if (!options.length) options.push(new Option('No available conversations', ''));
      picker.replaceChildren(...options);
      picker.value = this.saved.target ? JSON.stringify(this.saved.target) : '';
      picker.dataset.signature = signature; picker.dataset.target = workspaceTargetKey(this.saved.target);
    }
    if (!this.saved.target && targets.length) { this.choose(targets[Math.min(this.index, targets.length - 1)]); return; }
    if (!this.record && this.saved.target) this.bind();
    if (!this.record) { this.renderComposer(); return; }
    const tab = this.desk.state?.tabs.find(tab => tab.id === this.saved.target.tab);
    const pane = tab?.panes.find(pane => pane.id === this.saved.target.pane);
    if (this.valid()) {
      this.history.update(this.saved.target, true, pane.activity, pane.terminal_ansi || '');
      this.visual.update({...this.desk.state, selected: tab.id, selected_pane: pane.id});
      const reply = JSON.stringify(pane.activity?.turn_id || '');
      if (pane.activity?.state === 'ready') {
        if (this.lastReadyReply && reply !== this.lastReadyReply && !this.root.classList.contains('selected')) this.root.classList.add('has-reply');
        this.lastReadyReply = reply;
      }
      this.root.dataset.activity = pane.activity?.state || 'unknown';
      this.find('.pane-activity').textContent = ({working:'Working', ready:'Reply ready', idle:'Idle', waiting_input:'Waiting for input', stopped:'Stopped', failed:'Failed'})[pane.activity?.state] || 'Activity unknown';
    } else {
      this.root.dataset.activity = 'held';
      if (this.visual.context) this.visual.offline();
      this.find('.pane-activity').textContent = 'Identity held';
    }
    const attempt = this.record.attempt;
    if (attempt && ['pending', 'uncertain'].includes(attempt.state)) {
      const result = this.desk.state?.request_results?.find(result => result.request_id === attempt.id);
      if (result) this.settle(this.record, attempt, result);
    }
    this.renderComposer();
  }

  renderComposer() {
    const record = this.record, target = record?.draftTarget || this.saved.target;
    const valid = this.valid(target);
    this.root.classList.toggle('output-expanded', !!record?.outputExpanded);
    if (this.expandOutput) {
      this.expandOutput.textContent = record?.outputExpanded ? 'Show conversation' : 'Expand output';
      this.expandOutput.setAttribute('aria-pressed', String(!!record?.outputExpanded));
    }
    this.find('.recipient').textContent = target ? `${valid ? 'To' : 'Held · recipient changed or unavailable'} ${this.desk.label(target)}` : 'Choose an available agent conversation.';
    this.find('.recipient').title = target?.identity || '';
    this.find('.send-message').disabled = !valid || !record?.draft?.trim() || !!record?.attempt;
    this.find('.ask-selection').disabled = !valid || !!record?.attempt || !this.visual?.reference();
    this.find('.new-message').hidden = !record?.attempt || record.attempt.state === 'pending';
    this.find('.review-target').hidden = !this.currentTarget() || this.valid(this.saved.target);
    const selection = record?.reference?.selection;
    this.find('.selection-context').hidden = !selection;
    this.find('.selection-context span').textContent = selection ? `Artifact context: ${selection.value}` : '';
    this.find('.selection-context span').title = selection?.value || '';
    if (record?.attempt) this.status(record.attempt.state === 'pending' ? 'Sending exact text…' : record.attempt.state === 'submitted' ? 'Input submitted. Task completion is not established.' : 'Delivery uncertain. Not resent. Check the conversation before starting a new message.');
    else if (record?.status) this.status(record.status);
  }

  status(text) { this.find('.send-status').textContent = text || ''; }

  settle(record, attempt, result) {
    if (record.attempt !== attempt) return;
    attempt.state = result.delivery === 'submitted' ? 'submitted' : result.delivery === 'not_attempted' ? 'not_attempted' : 'uncertain';
    if (attempt.state === 'submitted') {
      record.status = 'Input submitted. Task completion is not established.';
      if (record.draft === attempt.text) { record.draft = ''; record.draftTarget = null; record.reference = null; }
      delete record.attempt;
    } else if (attempt.state === 'not_attempted') {
      record.status = result.error || 'Not sent. Review this message before sending.';
      delete record.attempt;
    }
    this.desk.persist();
    if (record === this.record) { this.find('.pane-draft').value = record.draft; this.renderComposer(); }
  }

  async send() {
    const record = this.record;
    if (!record?.draft?.trim() || record.attempt) return;
    const target = workspaceClone(record.draftTarget || this.saved.target);
    if (!this.valid(target)) { this.status('Held. The captured recipient is unavailable or changed.'); return; }
    const reference = workspaceClone(record.draftTarget ? record.reference : this.visual.reference());
    const attempt = {id: crypto.randomUUID(), state:'pending', text:record.draft, target, reference};
    record.draftTarget = target; record.attempt = attempt;
    this.desk.persist(); this.renderComposer(); this.status('Sending exact text…');
    try {
      const result = await this.desk.post('/api/request', {request:attempt.text, source:'typed', request_id:attempt.id, capture_target:target, ...(reference ? {visual_reference:reference} : {})});
      this.settle(record, attempt, result);
    } catch (error) {
      attempt.state = 'uncertain'; record.status = error.message;
      this.desk.persist(); if (record === this.record) this.renderComposer();
    }
    this.desk.refresh();
  }
}

class SessionWorkspace {
  constructor() {
    this.clientId = crypto.randomUUID();
    try { this.saved = JSON.parse(localStorage.getItem('jev-session-workspace') || '{}'); } catch { this.saved = {}; }
    this.saved.slots ||= [{}, {}];
    for (const slot of this.saved.slots) for (const record of Object.values(slot.sessions || {})) if (record.attempt?.state === 'pending') record.attempt.state = 'uncertain';
    this.panes = [0, 1].map(index => new SessionPane(this, index, this.saved.slots[index] ||= {}));
    this.addDivider();
    this.select(this.panes[this.saved.selected || 0]);
    this.refresh();
    this.timer = setInterval(() => this.refresh(), 1800);
    addEventListener('online', () => this.refresh());
    addEventListener('pageshow', () => this.refresh());
    document.addEventListener('visibilitychange', () => { if (!document.hidden) this.refresh(); });
  }
  addDivider() {
    const divider = document.createElement('div'); divider.className = 'pane-divider'; divider.tabIndex = 0;
    divider.setAttribute('role', 'separator'); divider.setAttribute('aria-label', 'Resize conversations'); divider.setAttribute('aria-orientation', 'vertical');
    divider.setAttribute('aria-valuemin', '25'); divider.setAttribute('aria-valuemax', '75');
    this.panes[0].root.after(divider);
    const resize = ratio => {
      this.saved.ratio = Math.min(.75, Math.max(.25, ratio));
      document.getElementById('sessions').style.setProperty('--ratio', this.saved.ratio);
      divider.setAttribute('aria-valuenow', Math.round(this.saved.ratio * 100)); this.persist();
    };
    resize(this.saved.ratio || .5);
    divider.onpointerdown = event => { divider.setPointerCapture(event.pointerId); divider.dragging = true; };
    divider.onpointermove = event => { if (!divider.dragging) return; const rect = document.getElementById('sessions').getBoundingClientRect(); resize((event.clientX - rect.left) / rect.width); };
    divider.onpointerup = () => { divider.dragging = false; };
    divider.onpointercancel = () => { divider.dragging = false; };
    divider.onkeydown = event => { if (['ArrowLeft', 'ArrowRight', 'Home'].includes(event.key)) { event.preventDefault(); resize(event.key === 'Home' ? .5 : this.saved.ratio + (event.key === 'ArrowLeft' ? -.05 : .05)); } };
  }
  persist() { try { localStorage.setItem('jev-session-workspace', JSON.stringify(this.saved)); } catch {} }
  select(pane) {
    this.saved.selected = pane.index;
    for (const item of this.panes) item.root.classList.toggle('selected', item === pane);
    pane.root.classList.remove('has-reply'); this.persist();
  }
  targets() {
    return (this.state?.tabs || []).flatMap(tab => tab.panes.filter(pane => pane.agent && pane.thread_id && pane.identity).map(pane => ({tab:tab.id, pane:pane.id, identity:pane.identity})));
  }
  label(target) {
    const tab = this.state?.tabs.find(tab => tab.id === target.tab);
    const pane = tab?.panes.find(pane => pane.id === target.pane);
    return `${tab?.name || target.tab} · ${pane?.provider || 'agent'} ${pane?.number || target.pane}`;
  }
  async post(path, body) {
    const response = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal:AbortSignal.timeout(90000)});
    const result = await response.json();
    if (!response.ok && !result.delivery) throw new Error(result.error || 'Request unavailable.');
    return result;
  }
  async refresh() {
    if (this.loading) return;
    this.loading = true;
    try {
      const response = await fetch('/api/state', {signal:AbortSignal.timeout(8000), cache:'no-store'});
      if (!response.ok) throw new Error('Desk unavailable.');
      const state = await response.json();
      if (!Array.isArray(state.tabs)) throw new Error('Invalid Desk state.');
      this.state = state; this.online = true;
      document.getElementById('connection').textContent = 'Connected';
    } catch {
      this.online = false; document.getElementById('connection').textContent = 'Disconnected · drafts saved';
    } finally {
      this.loading = false; for (const pane of this.panes) pane.update(); this.persist();
    }
  }
}
const sessionWorkspace = new SessionWorkspace();
