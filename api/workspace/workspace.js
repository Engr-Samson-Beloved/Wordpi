(() => {
  'use strict';

  const byId = id => document.getElementById(id);
  const W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main';
  const XML = 'http://www.w3.org/XML/1998/namespace';
  const state = {
    document: null, selected: 0, database: null, storageAvailable: true,
    textMode: 'changes', previewMode: 'original', passage: null, rewriteModel: '',
    feedbackCandidate: null, feedbackSelection: null, billing: null, page: 'review'
  };
  let saveTimer;
  let toastTimer;
  let dragDepth = 0;
  let previewGeneration = 0;
  let previewCleanup = [];
  let activeModelMenuTrigger = null;

  const words = text => (text.trim().match(/\S+/g) || []).length;
  const number = value => String(value).padStart(2, '0');
  const icon = name => '<svg aria-hidden="true"><use href="#i-' + name + '"/></svg>';
  const ngn = value => '₦' + Number(value || 0).toLocaleString('en-NG', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const count = value => Number(value || 0).toLocaleString('en-NG');
  const pi = value => Number(value || 0).toLocaleString('en-NG', { minimumFractionDigits: 3, maximumFractionDigits: 3 }) + ' PI';
  const piTokens = units => count(units) + ' PI tokens';

  function showWalletBalance(wallet) {
    const button = byId('wallet-button');
    if (!button) return;
    if (!state.billing || !state.billing.enabled) {
      button.textContent = 'Wallet · unavailable';
      button.title = 'Prepaid checkout is not configured. Local rewrites remain available.';
      return;
    }
    const units = wallet?.balance_units ?? Math.round(Number(wallet?.balance_pi || 0) * 1000);
    const reserved = Number(wallet?.reserved_units || 0);
    button.textContent = 'Wallet · ' + count(units) + ' PI · ' + ngn(wallet?.balance_ngn) + (reserved ? ' available' : '');
    button.title = piTokens(units) + ' available · ' + ngn(wallet?.balance_ngn) + ' Naira value' +
      (reserved ? ' · ' + piTokens(reserved) + ' temporarily reserved during an active rewrite, not yet final usage' : '');
  }

  function showRewriteModels(status) {
    const menus = Array.from(document.querySelectorAll('.rewrite-model-menu'));
    const models = status?.enabled && Array.isArray(status?.rewrite_models) ? status.rewrite_models : [];
    if (!menus.length || !models.length) {
      if (!models.length) state.rewriteModel = '';
      menus.forEach(menu => { menu.replaceChildren(); menu.hidden = true; });
      return;
    }
    const accountId = status.account?.account_id || 'browser';
    const storageKey = 'wordpi-rewrite-model:' + accountId;
    let savedModel = '';
    try { savedModel = localStorage.getItem(storageKey) || ''; } catch (_) {}
    const preferred = savedModel || status.default_rewrite_model || models[0].id;
    const selectedModel = models.some(model => model.id === preferred)
      ? preferred : models.some(model => model.id === status.default_rewrite_model)
        ? status.default_rewrite_model : models[0].id;
    state.rewriteModel = selectedModel;
    menus.forEach(menu => {
      const wasOpen = !menu.hidden;
      menu.replaceChildren(...models.map(model => {
        const option = document.createElement('button');
        option.type = 'button';
        option.className = 'rewrite-model-option';
        option.setAttribute('role', 'menuitemradio');
        option.setAttribute('aria-checked', String(model.id === selectedModel));
        option.dataset.modelId = model.id;
        option.textContent = model.label || 'High burn';
        return option;
      }));
      menu.hidden = !wasOpen;
      menu.closest('.rewrite-action-menu')?.querySelector('.rewrite-model-trigger')
        ?.setAttribute('aria-expanded', String(wasOpen));
    });
  }

  function closeRewriteModelMenu(restoreFocus = false) {
    document.querySelectorAll('.rewrite-model-menu').forEach(menu => { menu.hidden = true; });
    document.querySelectorAll('.rewrite-model-trigger').forEach(trigger => trigger.setAttribute('aria-expanded', 'false'));
    const trigger = activeModelMenuTrigger;
    activeModelMenuTrigger = null;
    if (restoreFocus && trigger) trigger.focus();
  }

  function selectRewriteModel(modelId) {
    const available = state.billing?.rewrite_models || [];
    if (!available.some(model => model.id === modelId)) return;
    state.rewriteModel = modelId;
    const accountId = state.billing?.account?.account_id || 'browser';
    try { localStorage.setItem('wordpi-rewrite-model:' + accountId, modelId); } catch (_) {}
    showRewriteModels(state.billing);
    closeRewriteModelMenu();
  }

  function selectedBurnLabel() {
    const models = state.billing?.rewrite_models || [];
    return models.find(model => model.id === state.rewriteModel)?.label || 'Low burn';
  }

  function setRewriteActionLabel(button, actionText, iconName) {
    if (!button) return;
    const canChooseBurn = state.billing?.enabled && state.billing?.rewrite_models?.length;
    const burn = canChooseBurn ? ' <span class="rewrite-burn-label">' + selectedBurnLabel() + '</span><span class="rewrite-model-chevron" aria-hidden="true">▾</span>' : '';
    button.innerHTML = icon(iconName) + actionText + burn;
  }

  function runRewriteAction(action) {
    if (action === 'passage') {
      const passage = activePassage(currentSection());
      if (passage) startRewrite(passage);
    } else if (action === 'feedback') {
      saveSelectionFeedback(true);
    } else {
      rewriteSection();
    }
  }

  async function refreshWallet() {
    try {
      const response = await fetch('/billing/status', { cache: 'no-store' });
      if (!response.ok) return;
      state.billing = await response.json();
      showWalletBalance(state.billing.wallet);
      showRewriteModels(state.billing);
      byId('settings-button').hidden = Boolean(state.billing.enabled);
    } catch (_) {
      const button = byId('wallet-button');
      if (button) button.textContent = 'Wallet · offline';
    }
  }

  function renderGenerationMeter(section) {
    const meter = byId('generation-meter');
    if (!meter || !section) return;
    const usage = section.usage;
    const visible = section.status === 'generating' || Boolean(usage) || Number.isFinite(section.latestGeneratedWords);
    meter.hidden = !visible;
    if (!visible) return;
    if (!usage) {
      meter.textContent = 'PI usage updates as each rewrite step finishes. The word count appears when the rewrite is ready.';
      return;
    }
    if (!usage.calls) {
      meter.textContent = section.status === 'generating'
        ? (usage.reserved_pi_tokens
          ? piTokens(usage.reserved_pi_tokens) + ' temporarily reserved. Final PI usage will update when this rewrite step finishes.'
          : 'PI usage updates as each rewrite step finishes. The word count appears when the rewrite is ready.')
        : 'No PI usage was recorded for this rewrite.';
      return;
    }
    const parts = [];
    const generating = section.status === 'generating';
    const finalVersion = section.versions?.[section.versionIndex];
    const finalWords = Number.isFinite(section.latestGeneratedWords)
      ? section.latestGeneratedWords
      : Number.isFinite(finalVersion?.generatedWords) ? finalVersion.generatedWords : null;
    if (generating) {
      parts.push(count(usage.output_words || 0) + ' words generated so far');
    } else if (finalWords !== null) {
      parts.push(count(finalWords) + ' words in this rewrite');
    }
    const usedPi = Number(usage.pi_used || 0);
    const usedUnits = usage.pi_tokens_used ?? Math.round(usedPi * 1000);
    const value = ngn(usage.charge_ngn);
    parts.push((usage.cost_estimated ? 'Estimated ' : '') + piTokens(usedUnits) + (usage.enabled ? ' burned' : ' used'));
    parts.push((usage.cost_estimated ? 'about ' : '') + value);
    if (Number(usage.reserved_pi_tokens || 0) > 0) {
      parts.push(piTokens(usage.reserved_pi_tokens) + ' temporarily reserved');
    }
    if (usage.enabled) {
      parts.push('balance ' + piTokens(usage.wallet_balance_units ?? Math.round(Number(usage.wallet_balance_pi || 0) * 1000)) +
        ' (' + ngn(usage.wallet_balance_ngn) + ')');
    }
    else parts.push('tracking only · no balance deducted');
    meter.textContent = parts.join(' · ');
  }

  function applyJobUsage(section, usage) {
    if (!usage) return;
    section.usage = usage;
    renderGenerationMeter(section);
    if (usage.enabled && Number.isFinite(Number(usage.wallet_balance_ngn))) {
      showWalletBalance({
        balance_ngn: usage.wallet_balance_ngn,
        balance_units: usage.wallet_balance_units,
        reserved_units: usage.wallet_reserved_units
      });
    }
  }

  async function refreshUsage() {
    try {
      const response = await fetch('/usage/today', { cache: 'no-store' });
      if (!response.ok) return;
      const usage = await response.json();
      const button = byId('usage-button');
      button.hidden = !usage.tracked;
      button.textContent = 'Today · ' + piTokens(usage.pi_tokens_used ?? Math.round(Number(usage.pi_used || 0) * 1000)) + ' · ' + count(usage.words_generated) + ' words';
      button.title = (usage.cost_estimated ? 'Estimated value ' : 'Usage value ') + ngn(usage.ngn_value) + '. Click to refresh.';
    } catch (_) {}
  }

  function notify(message) {
    const toast = byId('toast');
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 4200);
  }

  function openDatabase() {
    return new Promise(resolve => {
      if (!('indexedDB' in window)) {
        state.storageAvailable = false;
        resolve();
        return;
      }
      const request = indexedDB.open('ghostwriter-review', 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore('documents', { keyPath: 'id' });
      };
      request.onsuccess = () => {
        state.database = request.result;
        resolve();
      };
      request.onerror = () => {
        state.storageAvailable = false;
        resolve();
      };
      request.onblocked = () => {
        state.storageAvailable = false;
        resolve();
      };
    });
  }

  function databaseRequest(mode, operation) {
    return new Promise((resolve, reject) => {
      if (!state.database) {
        reject(new Error('Browser storage is unavailable'));
        return;
      }
      const transaction = state.database.transaction('documents', mode);
      const request = operation(transaction.objectStore('documents'));
      let result;
      request.onsuccess = () => { result = request.result; };
      transaction.oncomplete = () => resolve(result);
      transaction.onerror = () => reject(transaction.error || new Error('Storage failed'));
      transaction.onabort = () => reject(transaction.error || new Error('Storage failed'));
    });
  }

  async function saveDocument(doc) {
    if (!doc) return;
    doc.updatedAt = Date.now();
    try {
      await databaseRequest('readwrite', store => store.put(doc));
      if (state.document === doc) {
        try { localStorage.setItem('ghostwriter-current-document', doc.id); } catch (_) {}
      }
      state.storageAvailable = true;
      byId('storage-label').textContent = 'Saved in this browser';
      byId('save-state').textContent = 'Changes are saved in this browser';
    } catch (_) {
      state.storageAvailable = false;
      byId('storage-label').textContent = 'Storage unavailable';
      byId('save-state').textContent = 'Changes are kept for this session only';
    }
  }

  function scheduleSave() {
    clearTimeout(saveTimer);
    const doc = state.document;
    saveTimer = setTimeout(() => saveDocument(doc), 250);
  }

  function sectionFrom(title, blocks) {
    return {
      title,
      blocks,
      source: blocks.map(block => block.text).join('\n\n'),
      status: 'pending',
      versions: [],
      versionIndex: 0,
      feedback: '',
      jobId: null,
      error: '',
      warning: '',
      usage: null
    };
  }

  function createSections(blocks) {
    const sections = [];
    let title = 'Opening section';
    let current = [];
    let part = 0;
    let count = 0;
    function flush() {
      if (!current.length) return;
      part += 1;
      sections.push(sectionFrom(title + (part > 1 ? ' · Part ' + part : ''), current));
      current = [];
      count = 0;
    }
    function splitLargeBlock(block) {
      if (words(block.text) <= 450) return [block];
      const sentences = block.text.split(/(?<=[.!?])\s+(?=[A-Z0-9"'])/);
      const parts = [];
      let text = '';
      for (const sentence of sentences) {
        if (text && words(text) + words(sentence) > 450) {
          parts.push({ ...block, text });
          text = '';
        }
        text += (text ? ' ' : '') + sentence;
      }
      if (text) parts.push({ ...block, text });
      return parts;
    }
    for (const block of blocks.flatMap(item => item.kind === 'heading' ? [item] : splitLargeBlock(item))) {
      if (block.kind === 'heading') {
        flush();
        title = block.text.slice(0, 110);
        part = 0;
        continue;
      }
      if (!block.text.trim()) continue;
      const size = words(block.text);
      if (current.length && count + size > 450) flush();
      current.push(block);
      count += size;
    }
    flush();
    return sections;
  }

  function sampleDocument() {
    const sections = [
      ['Background', [
        'Public libraries provide information resources that support learning and community development. Their services give residents access to books, newspapers, and digital materials that may otherwise be difficult to obtain.',
        'The availability of these resources varies between communities. Understanding how residents use the library can help explain the gaps in access and the needs of different groups.'
      ]],
      ['Study objectives', [
        'The study examines how residents use public library services and identifies the resources they find most useful. It also considers the difficulties that affect access to information.'
      ]],
      ['Research approach', [
        'Information was gathered through questionnaires and discussions with library users. The responses were grouped according to the services used and the reasons given for visiting the library.'
      ]],
      ['Findings and discussion', [
        'Users described reading materials and internet access as important services. Some respondents also reported that limited opening hours made it difficult to visit the library regularly.'
      ]]
    ].map(([title, paragraphs]) => sectionFrom(title, paragraphs.map(text => ({ kind: 'body', text }))));
    return {
      id: 'ghostwriter-sample',
      title: 'Community Library Access',
      fileName: 'Community Library Access',
      format: 'sample',
      sample: true,
      sections,
      selected: 0,
      updatedAt: Date.now()
    };
  }

  function parseWordText(paragraph) {
    let text = '';
    const walker = document.createTreeWalker(paragraph, NodeFilter.SHOW_ELEMENT);
    let node;
    while ((node = walker.nextNode())) {
      if (node.namespaceURI !== W) continue;
      if (nearestWordParagraph(node) !== paragraph) continue;
      if (node.localName === 't') text += node.textContent;
      if (node.localName === 'tab') text += '\t';
      if (node.localName === 'br' || node.localName === 'cr') text += '\n';
    }
    return text.trim();
  }

  function nearestWordParagraph(node) {
    let parent = node.parentElement;
    while (parent && !(parent.namespaceURI === W && parent.localName === 'p')) parent = parent.parentElement;
    return parent;
  }

  function looksLikeHeading(text) {
    return text.length < 90 && (
      /^#{1,6}\s/.test(text) ||
      /^[A-Z][A-Z\s\d:.,-]{3,}$/.test(text) ||
      /^(chapter|section|appendix)\s+[\dIVX]+(?:\b|[.:])/i.test(text)
    );
  }

  async function readWord(buffer) {
    const zip = await JSZip.loadAsync(buffer);
    const entry = zip.file('word/document.xml');
    if (!entry) throw new Error('This file does not contain a Word document.');
    const xml = new DOMParser().parseFromString(await entry.async('string'), 'application/xml');
    if (xml.querySelector('parsererror')) throw new Error('The Word document could not be read.');
    const paragraphs = Array.from(xml.getElementsByTagNameNS(W, 'p'));
    return paragraphs.map((paragraph, index) => {
      const style = paragraph.getElementsByTagNameNS(W, 'pStyle')[0];
      const styleName = style ? style.getAttributeNS(W, 'val') || '' : '';
      const text = parseWordText(paragraph);
      const heading = /^(heading[1-9]?|title|subtitle)$/i.test(styleName) || looksLikeHeading(text);
      return { kind: heading ? 'heading' : 'body', text, docxIndex: index };
    }).filter(block => block.text);
  }

  function readPlainText(text) {
    return text.replace(/\r\n?/g, '\n').split(/\n\s*\n/).flatMap(part => {
      const lines = part.trim().split('\n');
      if (lines.length === 1) {
        const value = lines[0].trim();
        return value ? [{ kind: looksLikeHeading(value) ? 'heading' : 'body', text: value.replace(/^#{1,6}\s+/, '') }] : [];
      }
      const first = lines[0].trim();
      if (looksLikeHeading(first)) {
        const result = [{ kind: 'heading', text: first.replace(/^#{1,6}\s+/, '') }];
        const rest = lines.slice(1).join('\n').trim();
        if (rest) result.push({ kind: 'body', text: rest });
        return result;
      }
      return [{ kind: 'body', text: lines.join('\n').trim() }];
    }).filter(block => block.text);
  }

  async function readPdf(buffer) {
    const pdfjs = await import('/workspace/vendor/pdf.min.mjs');
    pdfjs.GlobalWorkerOptions.workerSrc = '/workspace/vendor/pdf.worker.min.mjs';
    const pdf = await pdfjs.getDocument({ data: new Uint8Array(buffer), isEvalSupported: false }).promise;
    const blocks = [];
    try {
      for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber++) {
        const page = await pdf.getPage(pageNumber);
        const content = await page.getTextContent();
        const lines = [];
        let line = '';
        let lastY = null;
        let lineHeight = 12;
        function finishLine() {
          if (line.trim()) lines.push({ text: line.trim(), y: lastY, height: lineHeight });
          line = '';
        }
        for (const item of content.items) {
          if (!('str' in item)) continue;
          const y = item.transform[5];
          const height = Math.abs(item.height) || 12;
          if (lastY !== null && Math.abs(y - lastY) > Math.max(3, height * .35)) finishLine();
          if (line && item.str && !/\s$/.test(line) && !/^\s/.test(item.str)) line += ' ';
          line += item.str;
          lastY = y;
          lineHeight = height;
          if (item.hasEOL) finishLine();
        }
        finishLine();
        let paragraph = '';
        let previous = null;
        function finishParagraph() {
          if (paragraph.trim()) blocks.push({ kind: 'body', text: paragraph.trim(), page: pageNumber });
          paragraph = '';
        }
        for (const item of lines) {
          const gap = previous && item.y !== null && previous.y !== null ? Math.abs(previous.y - item.y) : 0;
          if (looksLikeHeading(item.text)) {
            finishParagraph();
            blocks.push({ kind: 'heading', text: item.text, page: pageNumber });
          } else {
            if (gap > Math.max(item.height, previous ? previous.height : 0) * 1.8) finishParagraph();
            paragraph += (paragraph ? ' ' : '') + item.text;
          }
          previous = item;
        }
        finishParagraph();
      }
    } finally {
      await pdf.destroy();
    }
    return blocks;
  }

  async function loadFile(file) {
    const extension = file.name.split('.').pop().toLowerCase();
    if (!['docx', 'pdf', 'txt'].includes(extension)) {
      notify('Choose a Word, PDF, or text document.');
      return;
    }
    byId('upload-button').disabled = true;
    notify('Loading ' + file.name + '…');
    try {
      const buffer = await file.arrayBuffer();
      let blocks;
      if (extension === 'docx') blocks = await readWord(buffer);
      else if (extension === 'pdf') blocks = await readPdf(buffer.slice(0));
      else blocks = readPlainText(new TextDecoder().decode(buffer));
      const sections = createSections(blocks);
      if (!sections.length) throw new Error('No selectable text was found in this document.');
      const doc = {
        id: crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random(),
        title: file.name.replace(/\.[^.]+$/, '').replace(/[_-]+/g, ' '),
        fileName: file.name,
        format: extension,
        originalBytes: ['docx', 'pdf'].includes(extension) ? buffer : null,
        sample: false,
        sections,
        selected: 0,
        updatedAt: Date.now()
      };
      await saveDocument(state.document);
      state.document = doc;
      state.selected = 0;
      state.passage = null;
      showPage('review', 'Review');
      await saveDocument(doc);
      render();
      notify('Document loaded into the review workspace.');
    } catch (error) {
      notify(error.message || 'The document could not be loaded.');
    } finally {
      byId('upload-button').disabled = false;
      byId('file-input').value = '';
    }
  }

  function currentSection() {
    return state.document && state.document.sections[state.selected];
  }

  function workingText(section) {
    const version = section && section.versions[section.versionIndex];
    return version ? version.text : section ? section.source : '';
  }

  function activePassage(section) {
    const passage = state.passage;
    if (!passage || passage.section !== section || passage.baseText !== workingText(section)) return null;
    return passage;
  }

  function approvedCount(doc) {
    return doc.sections.filter(section => section.status === 'approved').length;
  }

  function previousApproved(index, doc) {
    return doc.sections.slice(0, index).every(section => section.status === 'approved');
  }

  function statusLabel(status) {
    return ({ pending: 'Ready', generating: 'Rewriting', review: 'Needs review', approved: 'Approved', error: 'Needs attention' })[status] || 'Ready';
  }

  function selectSection(index) {
    if (!state.document || index < 0 || index >= state.document.sections.length) return;
    if (state.page !== 'review') showPage('review', 'Review');
    clearTimeout(saveTimer);
    state.passage = null;
    state.feedbackCandidate = null;
    state.feedbackSelection = null;
    state.selected = index;
    state.document.selected = index;
    saveDocument(state.document);
    render();
  }

  function renderOutline(doc) {
    const approved = approvedCount(doc);
    byId('outline-name').textContent = doc.title;
    byId('outline-count').textContent = approved + ' / ' + doc.sections.length;
    byId('progress-fill').style.width = (100 * approved / doc.sections.length) + '%';
    const list = byId('outline-list');
    list.replaceChildren();
    doc.sections.forEach((section, index) => {
      const button = document.createElement('button');
      button.className = 'outline-item' + (index === state.selected ? ' selected' : '');
      if (index === state.selected) button.setAttribute('aria-current', 'true');
      const marker = document.createElement('span');
      marker.className = 'outline-index' + (section.status === 'approved' ? ' approved' : '');
      if (section.status === 'approved') marker.innerHTML = icon('check');
      else marker.textContent = number(index + 1);
      const label = document.createElement('span');
      label.className = 'outline-text';
      label.textContent = section.title;
      button.append(marker, label);
      button.addEventListener('click', () => selectSection(index));
      list.append(button);
    });
  }

  function wordChanges(before, after) {
    const a = before.match(/\s+|[^\s]+/g) || [];
    const b = after.match(/\s+|[^\s]+/g) || [];
    const changes = [];
    function add(type, text) {
      if (!text) return;
      const last = changes[changes.length - 1];
      if (last && last.type === type) last.text += text;
      else changes.push({ type, text });
    }
    if (a.length * b.length > 2000000) {
      let start = 0;
      while (start < a.length && start < b.length && a[start] === b[start]) start++;
      let end = 0;
      while (end < a.length - start && end < b.length - start &&
        a[a.length - end - 1] === b[b.length - end - 1]) end++;
      add('same', a.slice(0, start).join(''));
      add('removed', a.slice(start, a.length - end).join(''));
      add('added', b.slice(start, b.length - end).join(''));
      add('same', a.slice(a.length - end).join(''));
      return changes;
    }
    const width = b.length + 1;
    const table = new Uint32Array((a.length + 1) * width);
    for (let i = a.length - 1; i >= 0; i--) {
      for (let j = b.length - 1; j >= 0; j--) {
        table[i * width + j] = a[i] === b[j]
          ? 1 + table[(i + 1) * width + j + 1]
          : Math.max(table[(i + 1) * width + j], table[i * width + j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < a.length || j < b.length) {
      if (i < a.length && j < b.length && a[i] === b[j]) {
        add('same', a[i++]);
        j++;
      } else if (i < a.length && (j === b.length || table[(i + 1) * width + j] >= table[i * width + j + 1])) {
        add('removed', a[i++]);
      } else {
        add('added', b[j++]);
      }
    }
    return changes;
  }

  function renderTextComparison(section) {
    const version = section && section.versions[section.versionIndex];
    const source = byId('source-text');
    const draft = byId('diff-text');
    if (!version) {
      source.textContent = section ? section.source : '';
      draft.replaceChildren();
      return;
    }
    source.replaceChildren();
    draft.replaceChildren();
    for (const change of wordChanges(section.source, version.text)) {
      if (change.type !== 'added') {
        const span = document.createElement('span');
        if (change.type === 'removed') span.className = 'diff-removed';
        span.textContent = change.text;
        source.append(span);
      }
      if (change.type !== 'removed') {
        const span = document.createElement('span');
        if (change.type === 'added') span.className = 'diff-added';
        span.textContent = change.text;
        draft.append(span);
      }
    }
    const editing = state.textMode === 'edit';
    draft.hidden = editing;
    byId('output-text').hidden = !editing;
    for (const [id, selected] of [['changes-view', !editing], ['edit-view', editing]]) {
      byId(id).classList.toggle('selected', selected);
      byId(id).setAttribute('aria-pressed', String(selected));
    }
  }

  function feedbackCandidate(section) {
    const candidate = state.feedbackCandidate;
    return candidate && candidate.section === section && candidate.baseText === workingText(section) ? candidate : null;
  }

  function captureFeedbackSelection() {
    if (state.feedbackSelection) return;
    const section = currentSection();
    if (!section || section.status === 'approved' || section.status === 'generating' ||
      !section.versions[section.versionIndex]) return;
    const baseText = workingText(section);
    const editor = byId('output-text');
    let start;
    let end;
    if (document.activeElement === editor && !editor.hidden && editor.selectionStart !== editor.selectionEnd) {
      start = editor.selectionStart;
      end = editor.selectionEnd;
    } else {
      const selection = window.getSelection();
      const container = byId('diff-text');
      if (!selection || !selection.rangeCount || selection.isCollapsed ||
        !container.contains(selection.anchorNode) || !container.contains(selection.focusNode)) return;
      const range = selection.getRangeAt(0);
      const before = document.createRange();
      before.selectNodeContents(container);
      before.setEnd(range.startContainer, range.startOffset);
      start = before.toString().length;
      end = start + range.toString().length;
    }
    while (start < end && /\s/.test(baseText[start])) start++;
    while (end > start && /\s/.test(baseText[end - 1])) end--;
    if (start >= end || end > baseText.length) return;
    state.feedbackCandidate = { section, baseText, start, end, text: baseText.slice(start, end) };
    byId('flag-selection-button').disabled = false;
  }

  function renderFeedbackControls(section) {
    const editable = section.status !== 'approved' && section.status !== 'generating';
    const candidate = feedbackCandidate(section);
    byId('flag-selection-button').disabled = !editable || !candidate;
    const selection = state.feedbackSelection;
    if (selection && (selection.section !== section || selection.baseText !== workingText(section) || !editable)) {
      state.feedbackSelection = null;
    }
    byId('selection-feedback').hidden = !state.feedbackSelection;
    const records = section.feedbackRecords || [];
    byId('saved-feedback').hidden = !records.length;
    const list = byId('saved-feedback-list');
    list.replaceChildren();
    records.forEach(record => {
      const item = document.createElement('div');
      item.className = 'saved-feedback-item';
      const excerpt = document.createElement('p');
      excerpt.textContent = '“' + record.text + '”';
      const note = document.createElement('small');
      note.textContent = record.note || 'Preferred wording saved';
      item.append(excerpt, note);
      if (record.status === 'recorded' && editable && record.baseText === workingText(section)) {
        const retry = document.createElement('button');
        retry.className = 'button secondary compact';
        retry.textContent = 'Rewrite selection';
        retry.addEventListener('click', () => startFeedbackRepair(state.document, section, record));
        item.append(retry);
      } else {
        const status = document.createElement('small');
        status.textContent = record.status === 'repaired' ? ' · Rewrite prepared' : ' · Saved';
        item.append(status);
      }
      list.append(item);
    });
  }

  function openSelectionFeedback() {
    const section = currentSection();
    const candidate = feedbackCandidate(section);
    if (!candidate || section.status === 'approved' || section.status === 'generating') return;
    state.feedbackSelection = candidate;
    byId('flagged-text').textContent = candidate.text;
    byId('selection-note').value = '';
    byId('preferred-text').value = '';
    byId('selection-feedback').hidden = false;
    byId('selection-note').focus();
  }

  async function saveSelectionFeedback(rewrite) {
    const selection = state.feedbackSelection;
    const doc = state.document;
    const section = currentSection();
    if (!selection || selection.section !== section || selection.baseText !== workingText(section)) {
      state.feedbackSelection = null;
      byId('selection-feedback').hidden = true;
      notify('The draft changed. Highlight the passage again.');
      return;
    }
    const note = byId('selection-note').value.trim();
    const preferred = byId('preferred-text').value.trim();
    if (!note && !preferred) {
      byId('selection-note').focus();
      notify('Add a note or preferred wording first.');
      return;
    }
    const version = section.versions[section.versionIndex];
    const save = byId('save-feedback-button');
    const repair = byId('repair-feedback-button');
    save.disabled = repair.disabled = true;
    try {
      const response = await fetch('/review/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          document_id: doc.id,
          section_index: doc.sections.indexOf(section),
          source_text: section.source,
          draft_text: selection.baseText,
          start: Array.from(selection.baseText.slice(0, selection.start)).length,
          end: Array.from(selection.baseText.slice(0, selection.end)).length,
          note,
          preferred_text: preferred
        })
      });
      const result = await response.json();
      if (!response.ok || !result.id) throw new Error(result.detail || 'Feedback could not be saved.');
      const record = {
        id: result.id, baseText: selection.baseText, start: selection.start, end: selection.end,
        text: selection.text, note, preferred, status: 'recorded'
      };
      (section.feedbackRecords || (section.feedbackRecords = [])).push(record);
      (version.feedbackIds || (version.feedbackIds = [])).push(record.id);
      state.feedbackSelection = null;
      state.feedbackCandidate = null;
      await saveDocument(doc);
      if (state.document === doc) render();
      if (rewrite) await startFeedbackRepair(doc, section, record);
      else notify('Feedback saved.');
    } catch (error) {
      notify(typeof error.message === 'string' ? error.message : 'Feedback could not be saved.');
    } finally {
      save.disabled = repair.disabled = false;
    }
  }

  async function pollFeedbackRepair(doc, section, record) {
    try {
      while (true) {
        const response = await fetch('/review/feedback/' + encodeURIComponent(record.id));
        if (!response.ok) throw new Error('The saved feedback could not be opened.');
        const result = await response.json();
        applyJobUsage(section, result.usage);
        if (result.status === 'repaired' || result.status === 'approved') {
          if (!result.replacement) throw new Error('The rewrite was empty.');
          const baseVersion = section.versions[section.versionIndex];
          const text = record.baseText.slice(0, record.start) + result.replacement + record.baseText.slice(record.end);
          section.latestGeneratedWords = words(result.replacement);
          section.versions.push({
            text, generated: text, generatedWords: section.latestGeneratedWords,
            kind: 'rewrite', scope: 'feedback', feedback: section.feedback,
            feedbackIds: [...new Set([...(baseVersion?.feedbackIds || []), record.id])], createdAt: Date.now()
          });
          section.versionIndex = section.versions.length - 1;
          section.status = 'review';
          section.pendingFeedback = null;
          section.error = '';
          record.status = 'repaired';
          await saveDocument(doc);
          if (state.document === doc) render();
          notify('Selected passage rewritten. Review the new version.');
          return;
        }
        if (result.status !== 'running') throw new Error(result.error || 'The repair was interrupted.');
        await delay(1800);
      }
    } catch (error) {
      section.status = 'review';
      section.pendingFeedback = null;
      section.error = error.message || 'The repair could not be completed.';
      record.status = 'recorded';
      await saveDocument(doc);
      if (state.document === doc) render();
      notify('Repair stopped. Your feedback is saved.');
    } finally {
      refreshUsage();
      refreshWallet();
    }
  }

  async function startFeedbackRepair(doc, section, record) {
    if (section.status === 'generating' || section.status === 'approved' || workingText(section) !== record.baseText) {
      notify('The draft changed. Highlight the passage again to rewrite it.');
      return;
    }
    section.status = 'generating';
    section.pendingFeedback = record.id;
    section.error = '';
    if (state.document === doc) render();
    await saveDocument(doc);
    try {
      const response = await fetch('/review/feedback/' + encodeURIComponent(record.id) +
        '/repair?' + new URLSearchParams({
          use_examples: String(byId('use-examples').checked),
          model: state.billing?.enabled ? state.rewriteModel : ''
        }), { method: 'POST' });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || 'The repair could not start.');
      await pollFeedbackRepair(doc, section, record);
    } catch (error) {
      section.status = 'review';
      section.pendingFeedback = null;
      section.error = error.message || 'The repair could not start.';
      await saveDocument(doc);
      if (state.document === doc) render();
      notify('Could not start the repair. Your feedback is saved.');
    }
  }

  async function syncFeedbackApproval(doc, section) {
    const pending = section.pendingApproval;
    if (!pending) return;
    try {
      const response = await fetch('/review/feedback/approve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          document_id: doc.id, section_index: doc.sections.indexOf(section),
          feedback_ids: pending.ids, final_text: pending.text
        })
      });
      if (!response.ok) return;
      if (section.pendingApproval === pending) {
        section.pendingApproval = null;
        await saveDocument(doc);
      }
    } catch (_) {}
  }

  function renderChecks(section) {
    const target = byId('review-checks');
    const version = section.versions[section.versionIndex];
    if (!version) {
      target.textContent = '';
      return;
    }
    const numbers = text => (text.match(/\b\d+(?:[.,]\d+)*%?/g) || []).sort().join('|');
    const citations = text => (text.match(/\([^()\n]{0,100}\b(?:19|20)\d{2}[a-z]?[^()\n]{0,25}\)/g) || []).sort().join('|');
    const flags = [];
    if (numbers(section.source) !== numbers(version.text)) flags.push('Numbers differ from the source');
    if (citations(section.source) !== citations(version.text)) flags.push('Citations differ from the source');
    target.className = 'review-checks' + (flags.length ? ' warning' : '');
    target.textContent = flags.length ? flags.join(' · ') + '. Review before approving.' : 'Basic number and citation checks found no differences. Review meaning and voice before approving.';
  }

  function render() {
    const doc = state.document;
    const section = currentSection();
    if (!doc || !section) return;
    renderGenerationMeter(section);
    renderOutline(doc);
    byId('document-title').textContent = doc.title;
    const meta = byId('metadata');
    meta.replaceChildren();
    const totalWords = doc.sections.reduce((sum, item) => sum + words(item.source), 0);
    const labels = [doc.sample ? 'Sample document' : doc.format.toUpperCase() + ' document',
      doc.sections.length + (doc.sections.length === 1 ? ' section' : ' sections'),
      totalWords.toLocaleString() + ' words'];
    labels.forEach((text, index) => {
      const chip = document.createElement('span');
      chip.className = 'meta-chip' + (index === 0 ? ' sample' : '');
      chip.textContent = text;
      meta.append(chip);
    });
    byId('section-kicker').textContent = 'Section ' + number(state.selected + 1) + ' of ' + number(doc.sections.length);
    byId('section-title').textContent = section.title;
    const pill = byId('section-status');
    pill.className = 'status-pill' + (['review', 'error'].includes(section.status) ? ' review' : '');
    pill.replaceChildren();
    const dot = document.createElement('span');
    dot.className = 'status-dot';
    const keptOriginal = section.status === 'approved' && section.versions[section.versionIndex]?.kind === 'original';
    pill.append(dot, document.createTextNode(keptOriginal ? 'Original kept' : statusLabel(section.status)));
    byId('source-text').textContent = section.source;
    byId('source-count').textContent = words(section.source) + ' words';

    const version = section.versions[section.versionIndex];
    const hasOutput = Boolean(version);
    const generating = section.status === 'generating';
    const errorBanner = byId('rewrite-error');
    errorBanner.hidden = !(section.error || section.warning) || !hasOutput || generating;
    errorBanner.textContent = section.error
      ? 'Rewrite failed. The previous version was kept. ' + section.error
      : (section.warning || '');
    const passage = !generating ? activePassage(section) : null;
    byId('empty-output').hidden = Boolean(passage) || (hasOutput && !generating);
    byId('passage-focus').hidden = !passage;
    if (passage) {
      byId('focus-label').textContent = passage.label + (passage.basis === 'draft' ? ' from current draft' : ' from original');
      byId('focus-text').textContent = passage.text;
    }
    byId('output-editor').hidden = !hasOutput || generating;
    byId('review-controls').hidden = !hasOutput || generating;
    byId('copy-output-button').disabled = !hasOutput || generating;
    byId('select-passage-button').disabled = generating || section.status === 'approved' || !previousApproved(state.selected, doc);
    byId('output-count').textContent = hasOutput && !generating ? words(version.text) + ' words' : '';
    const empty = byId('empty-output');
    const art = empty.querySelector('.empty-art');
    const heading = empty.querySelector('strong');
    const description = empty.querySelector('p');
    const rewriteButton = byId('rewrite-button');
    const skipButton = byId('skip-button');
    art.innerHTML = generating ? '<span class="spinner"></span>' : '<svg viewBox="0 0 88 88"><rect x="19" y="13" width="43" height="57" rx="7" fill="#fff" stroke="#9cbdb3" stroke-width="1.6"/><path d="M28 29h24M28 37h20M28 45h14M28 53h17" stroke="#afc9c0" stroke-width="2.2" stroke-linecap="round"/><path d="m65 36 3.2 9.2L78 49l-9.8 3.7L65 62l-3.3-9.3L52 49l9.7-3.8z" fill="#237567" stroke="#fff" stroke-width="2" stroke-linejoin="round"/></svg>';
    const unlocked = previousApproved(state.selected, doc);
    heading.textContent = generating ? (section.pendingFeedback || section.pendingPassage ? 'Rewriting selected passage' : 'Rewriting this section') :
      !unlocked ? 'Waiting for earlier approval' : section.error ? 'Rewrite interrupted' : 'Ready to rewrite';
    description.textContent = generating ? 'Your draft will appear here when it is ready.' :
      !unlocked ? 'Approve the earlier sections to continue in order.' :
      section.error ? section.error : 'Generate a draft for this section, then review and edit it here.';
    rewriteButton.hidden = generating;
    rewriteButton.disabled = !unlocked;
    skipButton.hidden = generating;
    skipButton.disabled = !unlocked;
    setRewriteActionLabel(rewriteButton, section.error ? 'Retry rewrite' : 'Rewrite section', 'spark');
    setRewriteActionLabel(byId('rewrite-passage-button'), 'Rewrite passage', 'spark');
    setRewriteActionLabel(byId('repair-feedback-button'), 'Rewrite selection', 'spark');

    if (hasOutput && !generating) {
      const approved = section.status === 'approved';
      const editor = byId('output-text');
      editor.value = version.text;
      editor.readOnly = approved;
      editor.style.height = 'auto';
      editor.style.height = Math.max(210, Math.min(editor.scrollHeight + 3, 700)) + 'px';
      byId('feedback').value = section.feedback || '';
      byId('feedback').readOnly = approved;
      byId('approve-button').hidden = approved;
      byId('retry-button').hidden = approved;
      byId('skip-review-button').hidden = approved;
      byId('skip-review-button').disabled = !unlocked;
      byId('retry-button').disabled = !unlocked;
      setRewriteActionLabel(byId('retry-button'), 'Rewrite again', 'refresh');
      byId('reopen-button').hidden = !approved;
      byId('approve-button').disabled = !version.text.trim() || !unlocked;
      byId('version-label').hidden = section.versions.length < 2;
      byId('review-scope').hidden = version.scope !== 'passage';
      const select = byId('version-select');
      select.replaceChildren();
      section.versions.forEach((_, index) => {
        const option = document.createElement('option');
        option.value = String(index);
        option.textContent = 'Version ' + (index + 1);
        select.append(option);
      });
      select.value = String(section.versionIndex);
      select.disabled = approved;
      renderChecks(section);
      renderTextComparison(section);
      renderFeedbackControls(section);
    }
    byId('export-button').disabled = approvedCount(doc) !== doc.sections.length;
    byId('export-button').innerHTML = icon('download') +
      (doc.format === 'docx' ? 'Export approved document' : 'Export approved text');
  }

  function buildPrompt(doc, section) {
    const examples = byId('use-examples').checked ? doc.sections.filter(item => item.status === 'approved' && item.versions[item.versionIndex] &&
      item.versions[item.versionIndex].kind !== 'original' && item !== section).slice(-1) : [];
    let prompt = '';
    if (examples.length) {
      prompt += '\n\nApproved examples from this document for reference:\n';
      examples.forEach(item => {
        prompt += '\nSource:\n' + item.source.slice(0, 500) + '\nApproved rewrite:\n' + item.versions[item.versionIndex].text.slice(0, 600) + '\n';
      });
    }
    if (section.feedback.trim()) {
      prompt += '\n\nReviewer feedback for this section:\n' + section.feedback.trim().slice(0, 600);
    }
    return prompt;
  }

  const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

  async function pollJob(doc, section) {
    const jobId = section.jobId;
    try {
      while (true) {
        const response = await fetch('/rewrite/' + encodeURIComponent(jobId));
        if (!response.ok) throw new Error('The rewrite job is no longer available. You can retry this section.');
        const result = await response.json();
        applyJobUsage(section, result.usage);
        if (result.status === 'done') {
          const text = (result.rewritten || '').trim();
          if (!text) throw new Error('The model returned an empty rewrite.');
          const passage = section.pendingPassage;
          const requestedText = passage ? passage.baseText.slice(passage.start, passage.end) : section.source;
          const normalize = value => value.trim().replace(/\s+/g, ' ');
          if (normalize(text) === normalize(requestedText)) {
            throw new Error('The model returned the original text unchanged. Please retry.');
          }
          const resultText = passage
            ? passage.baseText.slice(0, passage.start) + text + passage.baseText.slice(passage.end)
            : text;
          section.latestGeneratedWords = words(text);
          section.versions.push({
            text: resultText,
            generated: resultText,
            generatedWords: section.latestGeneratedWords,
            kind: 'rewrite',
            scope: passage ? 'passage' : 'section',
            feedbackIds: passage ? [...(section.versions[section.versionIndex]?.feedbackIds || [])] : [],
            feedback: section.feedback,
            createdAt: Date.now()
          });
          section.versionIndex = section.versions.length - 1;
          section.status = 'review';
          section.jobId = null;
          section.pendingPassage = null;
          section.error = '';
          section.warning = result.warning || '';
          await saveDocument(doc);
          if (state.document === doc) render();
          notify(section.warning || 'Rewrite ready for review.');
          return;
        }
        if (result.status === 'error') throw new Error(result.error || 'The rewrite failed.');
        await delay(1800);
      }
    } catch (error) {
      section.status = section.versions.length ? 'review' : 'error';
      section.jobId = null;
      section.pendingPassage = null;
      section.error = error.message || 'The rewrite could not be completed.';
      section.warning = '';
      await saveDocument(doc);
      if (state.document === doc) render();
      notify('Rewrite stopped. Your source and saved versions are preserved.');
    } finally {
      refreshUsage();
      refreshWallet();
    }
  }

  async function startRewrite(passage = null) {
    const doc = state.document;
    const section = currentSection();
    if (!section || section.status === 'generating' || !previousApproved(state.selected, doc)) return;
    if (passage && (passage.section !== section || passage.baseText !== workingText(section))) {
      state.passage = null;
      render();
      notify('The text changed. Select the passage again.');
      return;
    }
    section.pendingPassage = passage ? {
      baseText: passage.baseText, start: passage.start, end: passage.end
    } : null;
    section.latestGeneratedWords = null;
    section.usage = null;
    state.passage = null;
    section.status = 'generating';
    section.error = '';
    section.warning = '';
    render();
    await saveDocument(doc);
    try {
      const form = new FormData();
      form.append('draft', passage ? passage.text : section.source);
      form.append('use_examples', String(byId('use-examples').checked));
      if (state.billing?.enabled && state.rewriteModel) form.append('model', state.rewriteModel);
      let prompt = buildPrompt(doc, section);
      if (passage) {
        prompt += '\n\nRewrite only the selected passage. Use the surrounding text for context and return only the selected passage.\n' +
          'Before:\n' + passage.baseText.slice(Math.max(0, passage.start - 200), passage.start) +
          '\nAfter:\n' + passage.baseText.slice(passage.end, passage.end + 200);
      }
      if (prompt.trim()) form.append('prompt_suffix', prompt.trim());
      const response = await fetch('/rewrite', { method: 'POST', body: form });
      const result = await response.json();
      if (!response.ok || !result.job_id) throw new Error(result.detail || 'Could not start the rewrite.');
      section.jobId = result.job_id;
      await saveDocument(doc);
      await pollJob(doc, section);
    } catch (error) {
      section.status = section.versions.length ? 'review' : 'error';
      section.error = error.message || 'Could not start the rewrite.';
      section.warning = '';
      section.jobId = null;
      section.pendingPassage = null;
      await saveDocument(doc);
      if (state.document === doc) render();
      notify('Could not start the rewrite.');
    }
  }

  function rewriteSection() {
    startRewrite();
  }

  function approveSection() {
    const section = currentSection();
    if (!section || !previousApproved(state.selected, state.document) ||
      !section.versions[section.versionIndex] || !section.versions[section.versionIndex].text.trim()) return;
    section.status = 'approved';
    section.error = '';
    state.passage = null;
    const doc = state.document;
    const version = section.versions[section.versionIndex];
    if (version.feedbackIds && version.feedbackIds.length) {
      section.pendingApproval = { ids: [...version.feedbackIds], text: version.text };
      syncFeedbackApproval(doc, section);
    }
    const next = doc.sections.findIndex((item, index) => index > state.selected && item.status !== 'approved');
    saveDocument(doc);
    if (next >= 0) selectSection(next);
    else {
      render();
      notify(approvedCount(doc) === doc.sections.length ? 'All sections approved. Your document is ready to export.' : 'Section approved.');
    }
  }

  function skipSection() {
    const section = currentSection();
    if (!section || section.status === 'generating' || section.status === 'approved' ||
      !previousApproved(state.selected, state.document)) return;
    section.versions.push({
      text: section.source,
      generated: null,
      kind: 'original',
      feedback: section.feedback,
      createdAt: Date.now()
    });
    section.versionIndex = section.versions.length - 1;
    approveSection();
  }

  function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  function approvedText(doc) {
    return doc.sections.map(section => section.title + '\n\n' + section.versions[section.versionIndex].text).join('\n\n');
  }

  function paragraphNodes(paragraph, tag) {
    return Array.from(paragraph.getElementsByTagNameNS(W, tag))
      .filter(node => nearestWordParagraph(node) === paragraph);
  }

  function replaceWordRuns(nodes, text) {
    const original = nodes.map(node => node.textContent).join('');
    const prefix = (original.match(/^\s*/) || [''])[0];
    const suffix = (original.match(/\s*$/) || [''])[0];
    const updated = prefix + text.replace(/\n/g, ' ').trim() + suffix;
    const ends = [];
    let length = 0;
    nodes.forEach(node => { length += node.textContent.length; ends.push(length); });
    const values = nodes.map(() => '');
    function owner(position) {
      const index = ends.findIndex(end => position < end);
      return index < 0 ? ends.length - 1 : index;
    }
    let offset = 0;
    for (const change of wordChanges(original, updated)) {
      if (change.type === 'added') {
        values[owner(Math.max(0, offset - 1))] += change.text;
      } else if (change.type === 'removed') {
        offset += change.text.length;
      } else {
        const end = offset + change.text.length;
        while (offset < end) {
          const index = owner(offset);
          const stop = Math.min(end, ends[index]);
          if (stop <= offset) throw new Error('The text runs could not be aligned.');
          values[index] += original.slice(offset, stop);
          offset = stop;
        }
      }
    }
    nodes.forEach((node, index) => {
      node.textContent = values[index];
      node.setAttributeNS(XML, 'xml:space', 'preserve');
    });
  }

  async function buildWordFile(doc, approvedOnly) {
    const zip = await JSZip.loadAsync(doc.originalBytes);
    const entry = zip.file('word/document.xml');
    const xml = new DOMParser().parseFromString(await entry.async('string'), 'application/xml');
    const paragraphs = Array.from(xml.getElementsByTagNameNS(W, 'p'));
    const replacements = new Map();
    for (const section of doc.sections) {
      const version = section.versions[section.versionIndex];
      const useDraft = version && (!approvedOnly || section.status === 'approved');
      const parts = useDraft
        ? version.text.split(/\n\s*\n/).map(text => text.trim()).filter(Boolean)
        : section.blocks.map(block => block.text);
      if (parts.length !== section.blocks.length) throw new Error('The draft paragraph count differs from the source.');
      section.blocks.forEach((block, index) => {
        if (block.docxIndex === undefined) return;
        const replacement = replacements.get(block.docxIndex) || { parts: [], changed: false };
        replacement.parts.push(parts[index]);
        replacement.changed = replacement.changed || parts[index] !== block.text;
        replacements.set(block.docxIndex, replacement);
      });
    }
    for (const [index, replacement] of replacements) {
      if (!replacement.changed) continue;
      const paragraph = paragraphs[index];
      if (!paragraph || ['sdt', 'fldChar', 'instrText', 'hyperlink', 'tab', 'br', 'cr', 'del', 'ins']
        .some(tag => paragraphNodes(paragraph, tag).length)) {
        throw new Error('A changed paragraph contains a field, link, or special formatting.');
      }
      const nodes = paragraphNodes(paragraph, 't');
      if (!nodes.length) throw new Error('A changed paragraph has no editable text.');
      replaceWordRuns(nodes, replacement.parts.join(' '));
    }
    zip.file('word/document.xml', new XMLSerializer().serializeToString(xml));
    return zip.generateAsync({ type: 'blob', mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' });
  }

  async function exportDocument() {
    const doc = state.document;
    if (!doc || approvedCount(doc) !== doc.sections.length) return;
    const base = doc.fileName.replace(/\.[^.]+$/, '') || doc.title;
    if (doc.format === 'docx' && doc.originalBytes) {
      try {
        const blob = await buildWordFile(doc, true);
        download(blob, base + '_approved.docx');
        notify('Approved Word document exported.');
        return;
      } catch (_) {
        const content = openDialog('Word layout needs review');
        previewMessage(content, 'The approved text could not be mapped safely to the original Word layout. You can return to the review or download the text without the layout.');
        const textButton = document.createElement('button');
        textButton.className = 'button secondary';
        textButton.textContent = 'Download text only';
        textButton.addEventListener('click', () => {
          byId('dialog').close();
          download(new Blob([approvedText(doc)], { type: 'text/plain;charset=utf-8' }), base + '_approved.txt');
        });
        content.append(textButton);
        return;
      }
    }
    download(new Blob([approvedText(doc)], { type: 'text/plain;charset=utf-8' }), base + '_approved.txt');
  }

  function clearPreview() {
    previewGeneration++;
    previewCleanup.forEach(cleanup => { try { cleanup(); } catch (_) {} });
    previewCleanup = [];
    byId('preview-content').replaceChildren();
  }

  function previewMessage(container, text) {
    const message = document.createElement('p');
    message.className = 'preview-message';
    message.textContent = text;
    container.append(message);
  }

  function previewText(container, doc, draft) {
    const page = document.createElement('div');
    page.className = 'preview-text-page';
    doc.sections.forEach(section => {
      const heading = document.createElement('h3');
      heading.textContent = section.title;
      const body = document.createElement('p');
      const version = section.versions[section.versionIndex];
      body.textContent = draft && version ? version.text : section.source;
      page.append(heading, body);
    });
    container.append(page);
  }

  async function previewWord(container, file, generation) {
    const frame = document.createElement('iframe');
    frame.className = 'preview-frame';
    frame.title = 'Formatted Word document preview';
    frame.setAttribute('sandbox', 'allow-same-origin');
    const loaded = new Promise(resolve => frame.addEventListener('load', resolve, { once: true }));
    frame.srcdoc = '<!doctype html><html><head><meta charset="utf-8">' +
      '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data: blob:; style-src \'unsafe-inline\'; font-src data: blob:">' +
      '</head><body></body></html>';
    container.append(frame);
    await loaded;
    if (generation !== previewGeneration) return;
    const frameDocument = frame.contentDocument;
    const style = frameDocument.createElement('style');
    style.textContent = 'html,body{margin:0;background:#e9efea}body{overflow-wrap:normal} .gw-page-wrapper{padding:14px 0!important;background:transparent!important} section.gw-page{margin:0 auto 14px!important;box-shadow:0 2px 10px #213b3025}';
    frameDocument.head.append(style);
    const target = frameDocument.createElement('div');
    frameDocument.body.append(target);
    frameDocument.addEventListener('click', event => {
      if (event.target.closest('a')) event.preventDefault();
    });
    await window.docx.renderAsync(file, target, frameDocument.head, {
      className: 'gw-page',
      inWrapper: true,
      breakPages: true,
      ignoreLastRenderedPageBreak: false,
      renderAltChunks: false,
      useBase64URL: true
    });
    if (generation !== previewGeneration) return;
    function fitPage() {
      const page = frameDocument.querySelector('section.gw-page');
      if (!page || !page.offsetWidth) return;
      frameDocument.body.style.zoom = '1';
      const scale = Math.min(1, (frame.clientWidth - 24) / page.offsetWidth);
      frameDocument.body.style.zoom = String(Math.max(.3, scale));
    }
    fitPage();
    if ('ResizeObserver' in window) {
      const observer = new ResizeObserver(fitPage);
      observer.observe(frame);
      previewCleanup.push(() => observer.disconnect());
    }
  }

  async function previewPdf(container, buffer, generation) {
    const pdfjs = await import('/workspace/vendor/pdf.min.mjs');
    pdfjs.GlobalWorkerOptions.workerSrc = '/workspace/vendor/pdf.worker.min.mjs';
    const task = pdfjs.getDocument({ data: new Uint8Array(buffer.slice(0)), isEvalSupported: false });
    previewCleanup.push(() => task.destroy());
    const pdf = await task.promise;
    if (generation !== previewGeneration) return;
    const first = await pdf.getPage(1);
    const size = first.getViewport({ scale: 1 });
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        observer.unobserve(entry.target);
        const holder = entry.target;
        pdf.getPage(Number(holder.dataset.page)).then(async page => {
          if (generation !== previewGeneration) return;
          const viewport = page.getViewport({ scale: Math.min(2, window.devicePixelRatio || 1.25) });
          const canvas = document.createElement('canvas');
          canvas.width = Math.ceil(viewport.width);
          canvas.height = Math.ceil(viewport.height);
          holder.style.aspectRatio = viewport.width + ' / ' + viewport.height;
          holder.replaceChildren(canvas);
          await page.render({ canvasContext: canvas.getContext('2d'), viewport }).promise;
        }).catch(() => { holder.textContent = 'This page could not be displayed.'; });
      }
    }, { root: container, rootMargin: '600px' });
    previewCleanup.push(() => observer.disconnect());
    for (let page = 1; page <= pdf.numPages; page++) {
      const holder = document.createElement('div');
      holder.className = 'pdf-page';
      holder.dataset.page = String(page);
      holder.style.aspectRatio = size.width + ' / ' + size.height;
      holder.textContent = 'Page ' + page;
      container.append(holder);
      observer.observe(holder);
    }
  }

  async function renderPreview() {
    clearPreview();
    const generation = previewGeneration;
    const doc = state.document;
    if (!doc) return;
    const mode = state.previewMode;
    const content = byId('preview-content');
    content.className = 'preview-content' + (mode === 'compare' ? ' compare' : '');
    document.querySelectorAll('[data-preview-mode]').forEach(button => {
      const selected = button.dataset.previewMode === mode;
      button.classList.toggle('selected', selected);
      button.setAttribute('aria-pressed', String(selected));
    });
    const hasDraft = doc.sections.some(section => section.versions[section.versionIndex]);
    const note = byId('preview-note');
    if (doc.format === 'docx') {
      note.textContent = 'Word layout preview · Complex diagrams and fonts may appear differently.';
    } else if (doc.format === 'pdf') {
      note.textContent = 'Original PDF pages include images. Drafts use text layout.';
    } else {
      note.textContent = 'Text layout preview';
    }
    const views = mode === 'compare' ? ['original', 'draft'] : [mode];
    for (const view of views) {
      if (generation !== previewGeneration) return;
      const column = document.createElement('section');
      column.className = 'preview-column';
      const title = document.createElement('div');
      title.className = 'preview-column-title';
      title.textContent = view === 'original' ? 'Original document' : 'Current draft';
      const scroll = document.createElement('div');
      scroll.className = 'preview-scroll';
      column.append(title, scroll);
      content.append(column);
      try {
        if (doc.format === 'docx' && doc.originalBytes) {
          let file = doc.originalBytes;
          if (view === 'draft' && hasDraft) file = await buildWordFile(doc, false);
          await previewWord(scroll, file, generation);
        } else if (doc.format === 'pdf' && view === 'original' && doc.originalBytes) {
          await previewPdf(scroll, doc.originalBytes, generation);
        } else if (doc.format === 'pdf' && view === 'original') {
          previewMessage(scroll, 'Upload this PDF again to see its original pages.');
        } else {
          previewText(scroll, doc, view === 'draft');
        }
      } catch (_) {
        if (generation !== previewGeneration) return;
        scroll.replaceChildren();
        previewMessage(scroll, view === 'draft'
          ? 'This draft could not be mapped safely to the original Word layout. Showing the draft text.'
          : 'The document layout could not be displayed. Showing extracted text.');
        previewText(scroll, doc, view === 'draft');
      }
    }
  }

  function openDialog(title) {
    byId('dialog').classList.remove('settings-dialog');
    byId('dialog-title').textContent = title;
    byId('dialog-content').replaceChildren();
    byId('dialog').showModal();
    return byId('dialog-content');
  }

  async function copyText(text, label) {
    if (!text) return false;
    try {
      if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const field = document.createElement('textarea');
      field.value = text;
      field.style.position = 'fixed';
      field.style.opacity = '0';
      const parent = document.querySelector('dialog[open]') || document.body;
      parent.append(field);
      field.focus();
      field.select();
      let copied = false;
      try { copied = document.execCommand('copy'); } catch (_) {}
      field.remove();
      if (!copied) {
        notify('Clipboard access was unavailable.');
        return false;
      }
    }
    notify(label + ' copied.');
    return true;
  }

  function documentText(doc, draft) {
    return doc.sections.map(section => {
      const text = draft ? workingText(section) : section.source;
      return section.title + '\n\n' + text;
    }).join('\n\n');
  }

  function showCopyDocument() {
    const doc = state.document;
    if (!doc) return;
    const content = openDialog('Copy document');
    const intro = document.createElement('p');
    intro.textContent = 'Choose which text to copy to your clipboard.';
    content.append(intro);
    [['Original document', false], ['Current draft', true]].forEach(([label, draft]) => {
      const button = document.createElement('button');
      button.className = 'saved-document';
      const title = document.createElement('span');
      title.textContent = label;
      const detail = document.createElement('small');
      detail.textContent = draft ? 'Uses saved rewrites where available' : 'Uses the uploaded source text';
      title.append(detail);
      button.append(title);
      button.addEventListener('click', async () => {
        if (await copyText(documentText(doc, draft), label)) byId('dialog').close();
      });
      content.append(button);
    });
  }

  function passageRanges(text, unit) {
    const paragraphs = [];
    function trimmed(start, end) {
      while (start < end && /\s/.test(text[start])) start++;
      while (end > start && /\s/.test(text[end - 1])) end--;
      return start < end ? { start, end, text: text.slice(start, end) } : null;
    }
    let start = 0;
    for (const match of text.matchAll(/\n\s*\n/g)) {
      const range = trimmed(start, match.index);
      if (range) paragraphs.push(range);
      start = match.index + match[0].length;
    }
    const last = trimmed(start, text.length);
    if (last) paragraphs.push(last);
    if (unit === 'paragraph') return paragraphs.map((range, index) => ({ ...range, label: 'Paragraph ' + (index + 1) }));
    const sentences = [];
    for (const paragraph of paragraphs) {
      let cursor = paragraph.start;
      const boundaries = /([.!?]+["'”’)]*)\s+(?=[A-Z0-9"'“‘])/g;
      for (const match of paragraph.text.matchAll(boundaries)) {
        const end = paragraph.start + match.index + match[1].length;
        const prefix = text.slice(cursor, end);
        if (/\b(?:Mr|Mrs|Ms|Dr|Prof|St|vs|al|e\.g|i\.e)\.$/i.test(prefix)) continue;
        const range = trimmed(cursor, end);
        if (range) sentences.push(range);
        cursor = paragraph.start + match.index + match[0].length;
      }
      const range = trimmed(cursor, paragraph.end);
      if (range) sentences.push(range);
    }
    return sentences.map((range, index) => ({ ...range, label: 'Sentence ' + (index + 1) }));
  }

  function showPassagePicker() {
    const section = currentSection();
    if (!section || section.status === 'approved' || section.status === 'generating' ||
      !previousApproved(state.selected, state.document)) return;
    const content = openDialog('Select a passage');
    const intro = document.createElement('p');
    intro.textContent = 'Load a sentence or paragraph into the rewrite panel.';
    content.append(intro);
    const version = section.versions[section.versionIndex];
    const basis = document.createElement('select');
    basis.className = 'passage-basis';
    basis.setAttribute('aria-label', 'Passage source');
    if (version) {
      [['draft', 'Current draft'], ['original', 'Original text']].forEach(([value, label]) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = label;
        basis.append(option);
      });
      content.append(basis);
    }
    let unit = 'paragraph';
    let selected = null;
    const tools = document.createElement('div');
    tools.className = 'passage-picker-tools';
    const switcher = document.createElement('div');
    switcher.className = 'view-switch';
    const list = document.createElement('div');
    list.className = 'passage-list';
    const message = document.createElement('p');
    message.className = 'picker-message';
    const actions = document.createElement('div');
    actions.className = 'picker-actions';
    const load = document.createElement('button');
    load.className = 'button primary';
    load.textContent = 'Load passage';
    const unitButtons = [];
    function mappedRange(range) {
      const base = workingText(section);
      const original = !version || basis.value === 'original';
      if (!original || base === section.source) return { ...range, baseText: base, basis: version ? 'draft' : 'original' };
      const start = base.indexOf(range.text);
      if (start < 0 || start !== base.lastIndexOf(range.text)) return null;
      return { ...range, start, end: start + range.text.length, baseText: base, basis: 'draft' };
    }
    function updateList() {
      selected = null;
      load.disabled = true;
      message.textContent = '';
      list.replaceChildren();
      unitButtons.forEach(({ button, value }) => {
        button.classList.toggle('selected', unit === value);
        button.setAttribute('aria-pressed', String(unit === value));
      });
      const text = version && basis.value === 'draft' ? version.text : section.source;
      for (const range of passageRanges(text, unit)) {
        const button = document.createElement('button');
        button.className = 'passage-option';
        const label = document.createElement('strong');
        label.textContent = range.label;
        const body = document.createElement('span');
        body.textContent = range.text;
        button.append(label, body);
        button.addEventListener('click', () => {
          list.querySelectorAll('.passage-option').forEach(item => item.classList.remove('selected'));
          button.classList.add('selected');
          selected = mappedRange(range);
          load.disabled = !selected;
          message.textContent = selected ? '' : 'This passage has changed in the draft. Choose it from the current draft instead.';
        });
        list.append(button);
      }
    }
    [['paragraph', 'Paragraphs'], ['sentence', 'Sentences']].forEach(([value, label]) => {
      const button = document.createElement('button');
      button.textContent = label;
      button.addEventListener('click', () => { unit = value; updateList(); });
      unitButtons.push({ button, value });
      switcher.append(button);
    });
    basis.addEventListener('change', updateList);
    load.addEventListener('click', () => {
      if (!selected) return;
      state.passage = { ...selected, section };
      byId('dialog').close();
      render();
    });
    tools.append(switcher);
    actions.append(load);
    content.append(tools, list, message, actions);
    updateList();
  }

  function showPage(page, title, intro = '') {
    state.page = page;
    byId('review-page').hidden = page !== 'review';
    byId('page-view').hidden = page === 'review';
    byId('view-label').textContent = title;
    byId('page-view-title').textContent = title;
    byId('page-view-intro').textContent = intro;
    const content = byId('page-view-content');
    content.replaceChildren();
    content.classList.remove('settings-layout');
    [
      ['review-button', 'review'],
      ['documents-button', 'documents'],
      ['guide-button', 'guide'],
      ['settings-button', 'settings']
    ].forEach(([id, key]) => {
      const button = byId(id);
      const active = page === key;
      button.classList.toggle('active', active);
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    return content;
  }

  function showReviewWorkspace() {
    showPage('review', 'Review');
    render();
  }

  async function showDocuments() {
    const content = showPage('documents', 'Documents', 'Open a saved document and continue where you left off.');
    let documents = state.document ? [state.document] : [];
    try {
      documents = await databaseRequest('readonly', store => store.getAll());
      documents.sort((a, b) => b.updatedAt - a.updatedAt);
    } catch (_) {}
    if (state.page !== 'documents') return;
    if (!documents.length) {
      const p = document.createElement('p');
      p.className = 'page-empty-note';
      p.textContent = 'No documents are saved in this browser yet.';
      content.append(p);
    }
    documents.forEach(doc => {
      const button = document.createElement('button');
      button.className = 'saved-document';
      const label = document.createElement('span');
      label.textContent = doc.title;
      const detail = document.createElement('small');
      detail.textContent = approvedCount(doc) + ' of ' + doc.sections.length + ' sections approved';
      label.append(detail);
      button.append(label);
      button.addEventListener('click', async () => {
        await saveDocument(state.document);
        state.document = doc;
        state.selected = Math.min(doc.selected || 0, doc.sections.length - 1);
        showReviewWorkspace();
        saveDocument(doc);
        resumeJobs(doc);
      });
      content.append(button);
    });
  }

  function showGuide() {
    const content = showPage('guide', 'Workflow guide', 'A simple path from upload to an approved document.');
    const list = document.createElement('ol');
    list.className = 'guide-steps';
    [
      'Upload a Word, PDF, or text document. The workspace groups its text by headings and paragraphs.',
      'Rewrite a section or selected passage when you are ready. Approved examples and saved feedback are optional and can be enabled before a rewrite.',
      'Compare the source with the editable rewrite. Add notes, request another version, or approve the section.',
      'Approval unlocks the next section. Your progress and feedback are saved in this browser.',
      'Export once every section is approved. Simple Word files can retain their document structure. PDF and complex Word files export as text.'
    ].forEach(text => {
      const item = document.createElement('li');
      item.textContent = text;
      list.append(item);
    });
    content.append(list);
  }

  async function showWallet() {
    await refreshWallet();
    const content = openDialog('WordPI wallet');
    const status = state.billing || { enabled: false };
    const intro = document.createElement('p');
    intro.className = 'wallet-intro';
    intro.textContent = status.enabled
      ? (status.database_shared
          ? (status.account?.authenticated
              ? 'Your PI balance is linked to your WordPI account and follows your account when you sign in again. Each rewrite shows its words, PI used, and Naira value.'
              : 'Your current PI balance is saved in this browser. Create a WordPI account to link it to a stable account ID and keep access when you sign in again.')
          : 'This app instance uses its own wallet database. Sign-in can identify your account here, while the wallet stays separate until this and the other WordPI environment use the same database.')
      : 'Wallet top-ups are not available yet. You can still track estimated PI and Naira usage after rewrites. No balance is deducted.';
    content.append(intro);
    if (status.enabled && !status.database_shared) {
      const storageNote = document.createElement('p');
      storageNote.className = 'wallet-account-required';
      storageNote.textContent = 'To share your WordPI ID and balance between local and deployed WordPI, configure WORDPI_DATABASE_URL with the same Supabase Postgres database in both environments.';
      content.append(storageNote);
    }
    if (!status.enabled) {
      const rateNote = document.createElement('p');
      rateNote.className = 'wallet-rate-note';
      rateNote.textContent = 'Current WordPI value · 1 PI ≈ ' + ngn(status.ngn_per_pi) + '. Rewrite usage is an estimate until wallet top-ups are available.';
      content.append(rateNote);
      return;
    }

    const balanceUnits = status.wallet?.balance_units ?? Math.round(Number(status.wallet?.balance_pi || 0) * 1000);
    const balance = document.createElement('div');
    balance.className = 'wallet-balance-card';
    balance.innerHTML = '<span>Available balance</span><strong></strong><small></small>';
    balance.querySelector('strong').textContent = piTokens(balanceUnits);
    const walletReserved = Number(status.wallet?.reserved_units || 0);
    balance.querySelector('small').textContent = 'Available value · ' + ngn(status.wallet?.balance_ngn) +
      (walletReserved ? ' · ' + piTokens(walletReserved) + ' temporarily reserved, not yet burned' : '');
    content.append(balance);

    const rate = document.createElement('p');
    rate.className = 'wallet-rate-note';
    rate.textContent = 'Calculation · PI used × ' + ngn(status.ngn_per_pi) + ' per PI = Naira value.';
    content.append(rate);

    if (!status.accounts_enabled) {
      const setup = document.createElement('p');
      setup.className = 'wallet-account-required';
      setup.textContent = 'Account sign-in is not configured. Add SUPABASE_URL and either SUPABASE_ANON_KEY or SUPABASE_PUBLISHABLE_KEY to the server .env file, then restart WordPI.';
      content.append(setup);
      return;
    }

    const accountCard = document.createElement('section');
    accountCard.className = 'wallet-account-card';
    const accountHeader = document.createElement('div');
    accountHeader.className = 'wallet-account-header';
    const accountTitle = document.createElement('div');
    const accountHeading = document.createElement('h3');
    accountHeading.textContent = status.account?.authenticated
      ? 'WordPI account'
      : status.account?.pending_confirmation ? 'Confirm your email' : 'Keep your wallet with your account';
    const accountSubtitle = document.createElement('p');
    accountSubtitle.textContent = status.account?.authenticated
      ? (status.account?.daily_refill?.enabled
          ? 'This account refills to ' + piTokens(status.account.daily_refill.tokens) + ' (' + ngn(status.account.daily_refill.amount_ngn) + ') once every 24 hours.'
          : 'Your wallet balance is linked to this account.')
      : status.account?.pending_confirmation
        ? 'Your wallet is linked. Confirm the email Supabase sent, then sign in here.'
        : 'Creating an account links the balance already shown above. You will need your email and password to sign in elsewhere.';
    accountTitle.append(accountHeading, accountSubtitle);
    accountHeader.append(accountTitle);
    accountCard.append(accountHeader);
    if (status.account?.authenticated && status.account?.daily_refill?.enabled) {
      const refillTime = document.createElement('small');
      refillTime.className = 'wallet-preview';
      refillTime.textContent = 'Next refill · ' + new Date(status.account.daily_refill.next_refill_at * 1000).toLocaleString();
      accountCard.append(refillTime);
    }

    if (status.account?.authenticated) {
      const identity = document.createElement('div');
      identity.className = 'wallet-account-identity';
      const emailRow = document.createElement('div');
      emailRow.innerHTML = '<span>Email</span><strong></strong>';
      emailRow.querySelector('strong').textContent = status.account.email || '';
      const idRow = document.createElement('div');
      idRow.innerHTML = '<span>WordPI ID</span><strong></strong>';
      idRow.querySelector('strong').textContent = status.account.account_id || '';
      identity.append(emailRow, idRow);
      const logout = document.createElement('button');
      logout.type = 'button';
      logout.className = 'button secondary wallet-account-logout';
      logout.textContent = 'Sign out';
      logout.addEventListener('click', async () => {
        logout.disabled = true;
        try {
          const response = await fetch('/account/logout', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
          });
          const result = await response.json();
          if (!response.ok) throw new Error(result.detail || 'Could not sign out.');
          byId('dialog').close();
          await showWallet();
        } catch (failure) {
          notify(failure.message || 'Could not sign out.');
          logout.disabled = false;
        }
      });
      accountCard.append(identity, logout);
    } else {
      const accountBody = document.createElement('div');
      accountBody.className = 'wallet-account-body';
      const modeSwitch = document.createElement('div');
      modeSwitch.className = 'wallet-account-modes';
      const accountError = document.createElement('small');
      accountError.className = 'wallet-error';
      accountError.setAttribute('role', 'alert');
      const renderAccountForm = mode => {
        accountBody.replaceChildren();
        accountError.textContent = '';
        modeSwitch.replaceChildren();
        [['register', 'Create account'], ['login', 'Sign in']].forEach(([value, label]) => {
          const modeButton = document.createElement('button');
          modeButton.type = 'button';
          modeButton.className = 'wallet-account-mode' + (mode === value ? ' is-active' : '');
          modeButton.textContent = label;
          modeButton.setAttribute('aria-pressed', String(mode === value));
          modeButton.addEventListener('click', () => renderAccountForm(value));
          modeSwitch.append(modeButton);
        });
        const accountForm = document.createElement('form');
        accountForm.className = 'wallet-account-form';
        const emailField = document.createElement('label');
        emailField.className = 'wallet-field';
        emailField.append(document.createTextNode('Email'));
        const accountEmail = document.createElement('input');
        accountEmail.type = 'email';
        accountEmail.required = true;
        accountEmail.maxLength = 254;
        accountEmail.autocomplete = 'email';
        accountEmail.placeholder = 'you@example.com';
        accountEmail.className = 'settings-control';
        emailField.append(accountEmail);
        const passwordField = document.createElement('label');
        passwordField.className = 'wallet-field';
        passwordField.append(document.createTextNode('Password'));
        const password = document.createElement('input');
        password.type = 'password';
        password.required = true;
        password.maxLength = 1024;
        password.minLength = mode === 'register' ? 12 : 1;
        password.autocomplete = mode === 'register' ? 'new-password' : 'current-password';
        password.className = 'settings-control';
        passwordField.append(password);
        accountForm.append(emailField, passwordField);
        if (mode === 'register') {
          const confirmField = document.createElement('label');
          confirmField.className = 'wallet-field';
          confirmField.append(document.createTextNode('Confirm password'));
          const confirm = document.createElement('input');
          confirm.type = 'password';
          confirm.required = true;
          confirm.minLength = 12;
          confirm.maxLength = 1024;
          confirm.autocomplete = 'new-password';
          confirm.className = 'settings-control';
          confirmField.append(confirm);
          accountForm.append(confirmField);
          password.addEventListener('input', () => {
            confirm.setCustomValidity(confirm.value && confirm.value !== password.value ? 'Passwords do not match.' : '');
          });
          confirm.addEventListener('input', () => {
            confirm.setCustomValidity(confirm.value !== password.value ? 'Passwords do not match.' : '');
          });
        }
        const submitAccount = document.createElement('button');
        submitAccount.type = 'submit';
        submitAccount.className = 'button primary wallet-account-submit';
        submitAccount.textContent = mode === 'register' ? 'Create account and link wallet' : 'Sign in';
        accountForm.append(accountError, submitAccount);
        accountForm.addEventListener('submit', async event => {
          event.preventDefault();
          accountError.textContent = '';
          submitAccount.disabled = true;
          submitAccount.textContent = mode === 'register' ? 'Creating account…' : 'Signing in…';
          try {
            const response = await fetch('/account/' + mode, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ email: accountEmail.value.trim(), password: password.value })
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.detail || 'Account request failed.');
            byId('dialog').close();
            await showWallet();
          } catch (failure) {
            accountError.textContent = failure.message || 'Account request failed.';
            submitAccount.disabled = false;
            submitAccount.textContent = mode === 'register' ? 'Create account and link wallet' : 'Sign in';
          }
        });
        accountBody.append(accountForm);
      };
      if (status.account?.pending_confirmation) {
        const pending = document.createElement('p');
        pending.className = 'wallet-account-required';
        pending.textContent = 'Check ' + (status.account.email || 'your email') + ' for the confirmation message from Supabase. Your current wallet remains linked while you confirm.';
        accountCard.append(pending);
      }
      accountCard.append(modeSwitch, accountBody);
      renderAccountForm(status.account?.pending_confirmation ? 'login' : 'register');
    }
    content.append(accountCard);

    if (!status.account?.authenticated) {
      const topupHint = document.createElement('p');
      topupHint.className = 'wallet-account-required';
      topupHint.textContent = status.account?.pending_confirmation
        ? 'Confirm your email and sign in before adding PI. Your current browser balance is still available for rewrites.'
        : 'Create an account or sign in before adding PI. Rewrites can still use a balance already in this browser.';
      content.append(topupHint);
      return;
    }

    if (status.test_refill_enabled) {
      const refillPanel = document.createElement('div');
      refillPanel.className = 'wallet-form';
      const testRefillAmount = ngn(status.test_refill_ngn);
      const note = document.createElement('small');
      note.className = 'wallet-preview';
      note.textContent = 'Developer test refill · restores this account to ' + testRefillAmount + ' of wallet value · no payment';
      const error = document.createElement('small');
      error.className = 'wallet-error';
      error.setAttribute('role', 'alert');
      const refill = document.createElement('button');
      refill.type = 'button';
      refill.className = 'button primary wallet-submit';
      refill.textContent = 'Refill test balance';
      refill.addEventListener('click', async () => {
        error.textContent = '';
        refill.disabled = true;
        refill.textContent = 'Refilling…';
        try {
          const response = await fetch('/billing/test-refill', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
          });
          const result = await response.json();
          if (!response.ok) throw new Error(result.detail || 'Test refill failed.');
          await refreshWallet();
          byId('dialog').close();
          await showWallet();
          const refillValue = ngn(result.target_ngn || status.test_refill_ngn);
          notify(result.refilled ? 'Test balance refilled to ' + refillValue + '.' : 'Test balance is already at ' + refillValue + '.');
        } catch (failure) {
          error.textContent = failure.message || 'Test refill failed.';
          refill.disabled = false;
          refill.textContent = 'Refill test balance';
        }
      });
      refillPanel.append(note, error, refill);
      content.append(refillPanel);
    } else {
      const form = document.createElement('form');
      form.className = 'wallet-form';
      const amountLabel = document.createElement('label');
      amountLabel.className = 'wallet-field';
      amountLabel.append(document.createTextNode('Top-up amount in naira'));
      const amount = document.createElement('input');
      amount.type = 'number';
      amount.min = String(status.minimum_topup_ngn || 1000);
      amount.max = '2000000';
      amount.step = '1000';
      amount.value = '1000';
      amount.className = 'settings-control';
      amountLabel.append(amount);
      const preview = document.createElement('small');
      preview.className = 'wallet-preview';
      amountLabel.append(preview);
      form.append(amountLabel);
      const emailLabel = document.createElement('label');
      emailLabel.className = 'wallet-field';
      emailLabel.append(document.createTextNode('Email for your payment receipt'));
      const email = document.createElement('input');
      email.type = 'email';
      email.required = true;
      email.maxLength = 254;
      email.autocomplete = 'email';
      email.value = status.account.email || '';
      email.className = 'settings-control';
      emailLabel.append(email);
      form.append(emailLabel);
      const error = document.createElement('small');
      error.className = 'wallet-error';
      error.setAttribute('role', 'alert');
      form.append(error);
      const submit = document.createElement('button');
      submit.type = 'submit';
      submit.className = 'button primary wallet-submit';
      submit.textContent = 'Continue to secure payment';
      form.append(submit);
      content.append(form);

      const updatePreview = () => {
        const amountNgn = Number(amount.value) || 0;
        const creditsUnits = status.ngn_per_pi > 0
          ? Math.floor(Math.max(0, amountNgn / status.ngn_per_pi) * 1000)
          : 0;
        preview.textContent = 'Estimated credit · ' + piTokens(creditsUnits) + ' · ' + ngn(amountNgn);
      };
      amount.addEventListener('input', updatePreview);
      updatePreview();
      form.addEventListener('submit', async event => {
        event.preventDefault();
        error.textContent = '';
        submit.disabled = true;
        submit.textContent = 'Opening payment…';
        try {
          const response = await fetch('/billing/topup', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ amount_ngn: Number(amount.value), email: email.value.trim() })
          });
          const result = await response.json();
          if (!response.ok || !result.authorization_url) throw new Error(result.detail || 'Payment could not be started.');
          window.location.assign(result.authorization_url);
        } catch (failure) {
          error.textContent = failure.message || 'Payment could not be started.';
          submit.disabled = false;
          submit.textContent = 'Continue to secure payment';
        }
      });
    }

    const recent = status.recent || [];
    if (recent.length) {
      const heading = document.createElement('h3');
      heading.className = 'wallet-history-title';
      heading.textContent = 'Recent activity';
      const list = document.createElement('div');
      list.className = 'wallet-history';
      recent.forEach(item => {
        const row = document.createElement('div');
        row.className = 'wallet-history-row';
        const kind = document.createElement('span');
        kind.textContent = item.kind === 'usage' ? 'Rewrite usage' : item.kind === 'topup' ? 'Wallet top-up' : item.kind === 'grant' ? 'WordPI credit' : item.kind === 'refill' ? 'Daily refill' : item.kind === 'test_refill' ? 'Test refill' : 'Balance adjustment';
        const units = document.createElement('strong');
        const sign = item.delta_pi >= 0 ? '+' : '−';
        units.textContent = sign + piTokens(Math.abs(item.delta_units ?? Math.round(Number(item.delta_pi || 0) * 1000))) + ' · ' + sign + ngn(Math.abs(item.delta_ngn));
        row.append(kind, units);
        list.append(row);
      });
      content.append(heading, list);
    }
  }

  async function showSettings() {
    const content = showPage('settings', 'API settings', 'Manage the provider keys and models used on this computer.');
    content.classList.add('settings-layout');
    const note = document.createElement('p');
    note.className = 'settings-intro';
    note.textContent = 'Keys are saved on this computer and never shown again after saving. Leave a key blank to keep the saved value.';
    content.append(note);
    const field = (labelText, type = 'text') => {
      const wrap = document.createElement('label');
      wrap.className = 'settings-field';
      const label = document.createElement('span');
      label.textContent = labelText;
      const input = document.createElement('input');
      input.type = type;
      input.autocomplete = 'new-password';
      input.autocapitalize = 'none';
      input.spellcheck = false;
      input.className = 'settings-control';
      wrap.append(label, input);
      content.append(wrap);
      return input;
    };
    const modelField = labelText => {
      const wrap = document.createElement('label');
      wrap.className = 'settings-field settings-model-field';
      const label = document.createElement('span');
      label.textContent = labelText;
      const select = document.createElement('select');
      select.className = 'settings-control';
      select.setAttribute('aria-label', labelText);
      const placeholder = document.createElement('option');
      placeholder.value = '';
      placeholder.textContent = 'Loading available models…';
      select.append(placeholder);
      const refresh = document.createElement('button');
      refresh.type = 'button';
      refresh.className = 'button secondary settings-refresh';
      refresh.textContent = 'Refresh model list';
      const status = document.createElement('small');
      status.className = 'settings-model-status';
      status.setAttribute('role', 'status');
      wrap.append(label, select, refresh, status);
      content.append(wrap);
      return {wrap, select, refresh, status};
    };
    const providerLabel = document.createElement('label');
    providerLabel.className = 'settings-field';
    providerLabel.append(document.createTextNode('Active provider'));
    const provider = document.createElement('select');
    provider.className = 'settings-control';
    [['freemodel', 'FreeModel · Gemini + Luna'], ['gemini', 'Gemini API'], ['groq', 'Groq API']].forEach(([value, label]) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      provider.append(option);
    });
    providerLabel.append(provider);
    content.append(providerLabel);
    const geminiModel = modelField('Gemini model');
    const freemodelModel = modelField('FreeModel model');
    const groqModel = modelField('Groq model');
    const reasoningLabel = document.createElement('label');
    reasoningLabel.className = 'settings-field';
    reasoningLabel.append(document.createTextNode('Gemini reasoning effort through FreeModel'));
    const reasoning = document.createElement('select');
    reasoning.className = 'settings-control';
    [['minimal', 'Minimal · lowest usage'], ['low', 'Low'], ['medium', 'Medium'], ['high', 'High']].forEach(([value, label]) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      reasoning.append(option);
    });
    reasoningLabel.append(reasoning);
    content.append(reasoningLabel);
    const groqReasoningLabel = document.createElement('label');
    groqReasoningLabel.className = 'settings-field';
    groqReasoningLabel.append(document.createTextNode('Groq reasoning effort'));
    const groqReasoning = document.createElement('select');
    groqReasoning.className = 'settings-control';
    [['low', 'Low · faster, lighter'], ['medium', 'Medium · balanced'], ['high', 'High · deeper reasoning']].forEach(([value, label]) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      groqReasoning.append(option);
    });
    groqReasoningLabel.append(groqReasoning);
    content.append(groqReasoningLabel);
    const pricingNote = document.createElement('p');
    pricingNote.className = 'settings-pricing-note';
    pricingNote.textContent = 'FreeModel model costs vary. Review the current rate for the selected model before rewriting. ';
    const pricingLink = document.createElement('a');
    pricingLink.href = 'https://freemodel.in/docs/pricing-and-tokens';
    pricingLink.target = '_blank';
    pricingLink.rel = 'noopener noreferrer';
    pricingLink.textContent = 'View model rates';
    pricingNote.append(pricingLink);
    content.append(pricingNote);
    const geminiKey = field('Gemini API key', 'password');
    const geminiKeySource = document.createElement('small');
    geminiKeySource.className = 'settings-key-source';
    geminiKey.parentElement.append(geminiKeySource);
    const clearGeminiLabel = document.createElement('label');
    clearGeminiLabel.className = 'settings-check';
    const clearGemini = document.createElement('input');
    clearGemini.type = 'checkbox';
    clearGeminiLabel.append(clearGemini, document.createTextNode('Remove saved Gemini key · use environment key if available'));
    content.append(clearGeminiLabel);
    const freemodelKey = field('FreeModel API key', 'password');
    const freemodelKeySource = document.createElement('small');
    freemodelKeySource.className = 'settings-key-source';
    freemodelKey.parentElement.append(freemodelKeySource);
    const clearFreeModelLabel = document.createElement('label');
    clearFreeModelLabel.className = 'settings-check';
    const clearFreeModel = document.createElement('input');
    clearFreeModel.type = 'checkbox';
    clearFreeModelLabel.append(clearFreeModel, document.createTextNode('Remove saved FreeModel key · use environment key if available'));
    content.append(clearFreeModelLabel);
    const groqKey = field('Groq API key', 'password');
    const groqKeySource = document.createElement('small');
    groqKeySource.className = 'settings-key-source';
    groqKey.parentElement.append(groqKeySource);
    const clearGroqLabel = document.createElement('label');
    clearGroqLabel.className = 'settings-check';
    const clearGroq = document.createElement('input');
    clearGroq.type = 'checkbox';
    clearGroqLabel.append(clearGroq, document.createTextNode('Remove saved Groq key · use environment key if available'));
    content.append(clearGroqLabel);
    const updateKeySource = (keyInput, clearInput, sourceNode, storedSource) => {
      if (keyInput.value.trim()) {
        sourceNode.textContent = 'A key pasted here is used for model loading and Test connection. Save it to use it for rewrites.';
      } else if (clearInput.checked) {
        sourceNode.textContent = 'The saved key will be removed. An environment key will be used if available.';
      } else if (storedSource === 'saved locally') {
        sourceNode.textContent = 'Current source · key saved in this app on this computer.';
      } else if (storedSource === 'environment') {
        sourceNode.textContent = 'Current source · environment key. Paste here to test another key.';
      } else {
        sourceNode.textContent = 'No key is configured. Paste one here to test it.';
      }
    };
    let geminiStoredSource = 'not configured';
    let freemodelStoredSource = 'not configured';
    let groqStoredSource = 'not configured';
    geminiKey.addEventListener('input', () => updateKeySource(geminiKey, clearGemini, geminiKeySource, geminiStoredSource));
    freemodelKey.addEventListener('input', () => updateKeySource(freemodelKey, clearFreeModel, freemodelKeySource, freemodelStoredSource));
    groqKey.addEventListener('input', () => updateKeySource(groqKey, clearGroq, groqKeySource, groqStoredSource));
    clearGemini.addEventListener('change', () => updateKeySource(geminiKey, clearGemini, geminiKeySource, geminiStoredSource));
    clearFreeModel.addEventListener('change', () => updateKeySource(freemodelKey, clearFreeModel, freemodelKeySource, freemodelStoredSource));
    clearGroq.addEventListener('change', () => updateKeySource(groqKey, clearGroq, groqKeySource, groqStoredSource));
    const setCurrentModel = (control, value) => {
      const option = document.createElement('option');
      option.value = value || '';
      option.textContent = value ? value + ' · current selection' : 'Choose a model';
      control.select.replaceChildren(option);
      control.select.value = value || '';
    };
    const loadModels = async (providerName, control, keyInput) => {
      control.refresh.disabled = true;
      control.status.classList.remove('is-error');
      control.status.textContent = 'Loading available models…';
      try {
        const response = await fetch('/settings/models', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({provider: providerName, api_key: keyInput.value.trim() || null})
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'The model list could not be loaded.');
        const selected = control.select.value;
        const models = Array.isArray(result.models) ? result.models : [];
        control.select.replaceChildren();
        models.forEach(model => {
          const option = document.createElement('option');
          option.value = model.id;
          option.textContent = model.label && model.label !== model.id
            ? model.label + ' · ' + model.id
            : model.id;
          control.select.append(option);
        });
        if (selected && !models.some(model => model.id === selected)) {
          const currentOption = document.createElement('option');
          currentOption.value = selected;
          currentOption.textContent = selected + ' · current selection';
          control.select.append(currentOption);
        }
        if (!models.length && !selected) {
          const emptyOption = document.createElement('option');
          emptyOption.value = '';
          emptyOption.textContent = 'No models available';
          control.select.append(emptyOption);
        }
        if (selected) control.select.value = selected;
        else if (models.length) control.select.value = models[0].id;
        control.status.textContent = models.length
          ? models.length + ' models available · key ' + (result.key_source || 'source unknown')
          : (result.message || 'No models were returned.');
      } catch (error) {
        control.status.textContent = error.message;
        control.status.classList.add('is-error');
      } finally {
        control.refresh.disabled = false;
      }
    };
    geminiModel.refresh.addEventListener('click', () => loadModels('gemini', geminiModel, geminiKey));
    freemodelModel.refresh.addEventListener('click', () => loadModels('freemodel', freemodelModel, freemodelKey));
    groqModel.refresh.addEventListener('click', () => loadModels('groq', groqModel, groqKey));
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'button primary';
    save.textContent = 'Save and apply';
    const testButton = document.createElement('button');
    testButton.type = 'button';
    testButton.className = 'button secondary settings-test-button';
    testButton.textContent = 'Test connection';
    const actionRow = document.createElement('div');
    actionRow.className = 'settings-action-row';
    actionRow.append(testButton, save);
    const testNote = document.createElement('small');
    testNote.className = 'settings-test-note';
    testNote.textContent = 'Testing sends a very short prompt and may use a few provider tokens. Gemini tests stop after 20 seconds. This does not save your settings.';
    const status = document.createElement('p');
    status.className = 'settings-message';
    status.setAttribute('role', 'status');
    content.append(actionRow, testNote, status);

    const geminiCard = document.createElement('section');
    geminiCard.className = 'settings-provider-card';
    const geminiHeading = document.createElement('h3');
    geminiHeading.textContent = 'Gemini API';
    const geminiDescription = document.createElement('p');
    geminiDescription.textContent = 'Use a Google Gemini key and select a model available to that key.';
    geminiCard.append(geminiHeading, geminiDescription);
    content.insertBefore(geminiCard, geminiModel.wrap);
    geminiCard.append(geminiModel.wrap, geminiKey.parentElement, clearGeminiLabel);

    const freemodelCard = document.createElement('section');
    freemodelCard.className = 'settings-provider-card';
    const freemodelHeading = document.createElement('h3');
    freemodelHeading.textContent = 'FreeModel';
    const freemodelDescription = document.createElement('p');
    freemodelDescription.textContent = 'Choose any chat model available to your FreeModel key.';
    freemodelCard.append(freemodelHeading, freemodelDescription);
    content.insertBefore(freemodelCard, freemodelModel.wrap);
    freemodelCard.append(freemodelModel.wrap, freemodelKey.parentElement, clearFreeModelLabel, reasoningLabel, pricingNote);

    const groqCard = document.createElement('section');
    groqCard.className = 'settings-provider-card';
    const groqHeading = document.createElement('h3');
    groqHeading.textContent = 'Groq';
    const groqDescription = document.createElement('p');
    groqDescription.textContent = 'Use Groq-hosted chat models. GPT-OSS 120B is selected by default with medium reasoning.';
    groqCard.append(groqHeading, groqDescription);
    content.insertBefore(groqCard, groqModel.wrap);
    groqCard.append(groqModel.wrap, groqKey.parentElement, clearGroqLabel, groqReasoningLabel);

    const cardGrid = document.createElement('div');
    cardGrid.className = 'settings-provider-grid';
    content.insertBefore(cardGrid, geminiCard);
    cardGrid.append(geminiCard, freemodelCard, groqCard);
    const updateActiveProvider = () => {
      geminiCard.classList.toggle('is-active', provider.value === 'gemini');
      freemodelCard.classList.toggle('is-active', provider.value === 'freemodel');
      groqCard.classList.toggle('is-active', provider.value === 'groq');
    };
    provider.addEventListener('change', updateActiveProvider);
    save.disabled = true;
    try {
      const response = await fetch('/settings', { cache: 'no-store' });
      if (!response.ok) throw new Error('Settings could not be loaded.');
      const current = await response.json();
      provider.value = current.provider;
      updateActiveProvider();
      setCurrentModel(geminiModel, current.gemini_model);
      setCurrentModel(freemodelModel, current.freemodel_model);
      setCurrentModel(groqModel, current.groq_model || 'openai/gpt-oss-120b');
      reasoning.value = current.freemodel_reasoning_effort || 'minimal';
      groqReasoning.value = current.groq_reasoning_effort || 'medium';
      geminiKey.placeholder = current.gemini_configured ? 'Saved · paste to replace' : 'Paste Gemini API key';
      freemodelKey.placeholder = current.freemodel_configured ? 'Saved · paste to replace' : 'Paste FreeModel API key';
      groqKey.placeholder = current.groq_configured ? 'Saved · paste to replace' : 'Paste Groq API key';
      geminiStoredSource = current.gemini_key_source || (current.gemini_configured ? 'environment' : 'not configured');
      freemodelStoredSource = current.freemodel_key_source || (current.freemodel_configured ? 'environment' : 'not configured');
      groqStoredSource = current.groq_key_source || (current.groq_configured ? 'environment' : 'not configured');
      updateKeySource(geminiKey, clearGemini, geminiKeySource, geminiStoredSource);
      updateKeySource(freemodelKey, clearFreeModel, freemodelKeySource, freemodelStoredSource);
      updateKeySource(groqKey, clearGroq, groqKeySource, groqStoredSource);
      status.textContent = 'Gemini key ' + (current.gemini_configured ? 'configured' : 'not set') +
        ' · FreeModel key ' + (current.freemodel_configured ? 'configured' : 'not set') +
        ' · Groq key ' + (current.groq_configured ? 'configured' : 'not set');
      save.disabled = false;
      loadModels('gemini', geminiModel, geminiKey);
      loadModels('freemodel', freemodelModel, freemodelKey);
      loadModels('groq', groqModel, groqKey);
    } catch (error) {
      status.textContent = error.message;
      status.classList.add('is-error');
      return;
    }
    clearGemini.addEventListener('change', () => { geminiKey.disabled = clearGemini.checked; });
    clearFreeModel.addEventListener('change', () => { freemodelKey.disabled = clearFreeModel.checked; });
    clearGroq.addEventListener('change', () => { groqKey.disabled = clearGroq.checked; });
    testButton.addEventListener('click', async () => {
      const providerName = provider.value;
      const isGemini = providerName === 'gemini';
      const isGroq = providerName === 'groq';
      const keyInput = isGemini ? geminiKey : isGroq ? groqKey : freemodelKey;
      const clearSaved = isGemini ? clearGemini : isGroq ? clearGroq : clearFreeModel;
      const model = isGemini ? geminiModel.select.value : isGroq ? groqModel.select.value : freemodelModel.select.value;
      if (!model) {
        status.textContent = 'Choose a model before testing.';
        status.classList.add('is-error');
        return;
      }
      if (clearSaved.checked && !keyInput.value.trim()) {
        status.textContent = 'Paste a key to test before removing the saved key.';
        status.classList.add('is-error');
        return;
      }
      testButton.disabled = true;
      save.disabled = true;
      status.classList.remove('is-error');
      status.textContent = isGemini ? 'Testing Gemini API · up to 20 seconds…' : isGroq ? 'Testing Groq…' : 'Testing FreeModel…';
      try {
        const response = await fetch('/settings/test', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            provider: provider.value,
            api_key: keyInput.value.trim() || null,
            model,
            reasoning_effort: isGroq ? groqReasoning.value : reasoning.value
          })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Connection test failed.');
        status.textContent = result.message || 'Connection test succeeded.';
      } catch (error) {
        status.textContent = error.message;
        status.classList.add('is-error');
      } finally {
        testButton.disabled = false;
        save.disabled = false;
      }
    });
    save.addEventListener('click', async () => {
      save.disabled = true;
      testButton.disabled = true;
      status.classList.remove('is-error');
      status.textContent = 'Saving settings…';
      try {
        const response = await fetch('/settings', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            provider: provider.value,
            gemini_model: geminiModel.select.value,
            freemodel_model: freemodelModel.select.value,
            groq_model: groqModel.select.value,
            freemodel_reasoning_effort: reasoning.value,
            groq_reasoning_effort: groqReasoning.value,
            gemini_api_key: geminiKey.value,
            freemodel_api_key: freemodelKey.value,
            groq_api_key: groqKey.value,
            clear_gemini: clearGemini.checked,
            clear_freemodel: clearFreeModel.checked,
            clear_groq: clearGroq.checked
          })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Settings could not be saved.');
        geminiKey.value = '';
        freemodelKey.value = '';
        groqKey.value = '';
        clearGemini.checked = false;
        clearFreeModel.checked = false;
        clearGroq.checked = false;
        geminiKey.disabled = false;
        freemodelKey.disabled = false;
        groqKey.disabled = false;
        geminiKey.placeholder = result.gemini_configured ? 'Saved · paste to replace' : 'Paste Gemini API key';
        freemodelKey.placeholder = result.freemodel_configured ? 'Saved · paste to replace' : 'Paste FreeModel API key';
        groqKey.placeholder = result.groq_configured ? 'Saved · paste to replace' : 'Paste Groq API key';
        geminiStoredSource = result.gemini_key_source || (result.gemini_configured ? 'saved locally' : 'not configured');
        freemodelStoredSource = result.freemodel_key_source || (result.freemodel_configured ? 'saved locally' : 'not configured');
        groqStoredSource = result.groq_key_source || (result.groq_configured ? 'saved locally' : 'not configured');
        updateKeySource(geminiKey, clearGemini, geminiKeySource, geminiStoredSource);
        updateKeySource(freemodelKey, clearFreeModel, freemodelKeySource, freemodelStoredSource);
        updateKeySource(groqKey, clearGroq, groqKeySource, groqStoredSource);
        status.textContent = 'Saved. Active provider: ' + result.provider + '.';
        refreshUsage();
      } catch (error) {
        status.textContent = error.message;
        status.classList.add('is-error');
      } finally {
        save.disabled = false;
        testButton.disabled = false;
      }
    });
  }

  function resumeJobs(doc) {
    doc.sections.forEach(section => {
      if (section.pendingApproval) syncFeedbackApproval(doc, section);
      if (section.status !== 'generating') return;
      if (section.pendingFeedback) {
        const record = (section.feedbackRecords || []).find(item => item.id === section.pendingFeedback);
        if (record) pollFeedbackRepair(doc, section, record);
        else {
          section.status = 'review';
          section.pendingFeedback = null;
          saveDocument(doc);
        }
      } else if (section.jobId) pollJob(doc, section);
      else {
        section.status = section.versions.length ? 'review' : 'error';
        section.error = 'The previous rewrite was interrupted. Please retry.';
        saveDocument(doc);
      }
    });
  }

  byId('upload-button').addEventListener('click', () => byId('file-input').click());
  byId('file-input').addEventListener('change', event => {
    if (event.target.files[0]) loadFile(event.target.files[0]);
  });
  document.addEventListener('selectionchange', captureFeedbackSelection);
  byId('diff-text').addEventListener('mouseup', captureFeedbackSelection);
  ['select', 'mouseup', 'keyup'].forEach(event => byId('output-text').addEventListener(event, captureFeedbackSelection));
  byId('flag-selection-button').addEventListener('pointerdown', event => event.preventDefault());
  byId('flag-selection-button').addEventListener('click', openSelectionFeedback);
  byId('cancel-feedback-button').addEventListener('click', () => {
    state.feedbackSelection = null;
    state.feedbackCandidate = null;
    byId('selection-feedback').hidden = true;
    byId('flag-selection-button').disabled = true;
  });
  byId('save-feedback-button').addEventListener('click', () => saveSelectionFeedback(false));
  byId('copy-document-button').addEventListener('click', showCopyDocument);
  byId('copy-source-button').addEventListener('click', () => {
    const section = currentSection();
    if (section) copyText(section.source, 'Original section');
  });
  byId('copy-output-button').addEventListener('click', () => {
    const section = currentSection();
    if (section && section.versions[section.versionIndex]) copyText(workingText(section), 'Current rewrite');
  });
  byId('select-passage-button').addEventListener('click', showPassagePicker);
  byId('copy-passage-button').addEventListener('click', () => {
    const passage = activePassage(currentSection());
    if (passage) copyText(passage.text, 'Selected passage');
  });
  byId('clear-passage-button').addEventListener('click', () => {
    state.passage = null;
    render();
  });
  byId('skip-button').addEventListener('click', skipSection);
  byId('skip-review-button').addEventListener('click', skipSection);
  byId('approve-button').addEventListener('click', approveSection);
  byId('reopen-button').addEventListener('click', () => {
    currentSection().status = 'review';
    scheduleSave();
    render();
  });
  byId('output-text').addEventListener('input', event => {
    const section = currentSection();
    const version = section && section.versions[section.versionIndex];
    if (!version || section.status === 'approved') return;
    version.text = event.target.value;
    if (version.kind === 'original') version.kind = 'edited';
    state.feedbackCandidate = null;
    state.feedbackSelection = null;
    byId('selection-feedback').hidden = true;
    byId('flag-selection-button').disabled = true;
    if (state.passage) {
      state.passage = null;
      byId('passage-focus').hidden = true;
    }
    byId('output-count').textContent = words(version.text) + ' words';
    byId('approve-button').disabled = !version.text.trim();
    renderChecks(section);
    renderTextComparison(section);
    scheduleSave();
  });
  byId('changes-view').addEventListener('click', () => {
    state.feedbackCandidate = state.feedbackSelection = null;
    state.textMode = 'changes';
    renderTextComparison(currentSection());
    renderFeedbackControls(currentSection());
  });
  byId('edit-view').addEventListener('click', () => {
    state.feedbackCandidate = state.feedbackSelection = null;
    state.textMode = 'edit';
    renderTextComparison(currentSection());
    renderFeedbackControls(currentSection());
    const editor = byId('output-text');
    editor.style.height = 'auto';
    editor.style.height = Math.max(210, Math.min(editor.scrollHeight + 3, 700)) + 'px';
    editor.focus();
  });
  byId('feedback').addEventListener('input', event => {
    const section = currentSection();
    if (!section || section.status === 'approved') return;
    section.feedback = event.target.value;
    scheduleSave();
  });
  byId('version-select').addEventListener('change', event => {
    state.passage = null;
    state.feedbackCandidate = null;
    state.feedbackSelection = null;
    currentSection().versionIndex = Number(event.target.value);
    scheduleSave();
    render();
  });
  byId('export-button').addEventListener('click', exportDocument);
  byId('preview-button').addEventListener('click', () => {
    state.previewMode = currentSection() && currentSection().versions.length ? 'compare' : 'original';
    byId('preview-dialog').showModal();
    renderPreview();
  });
  byId('close-preview').addEventListener('click', () => byId('preview-dialog').close());
  byId('preview-dialog').addEventListener('close', clearPreview);
  document.querySelectorAll('[data-preview-mode]').forEach(button => {
    button.addEventListener('click', () => {
      state.previewMode = button.dataset.previewMode;
      renderPreview();
    });
  });
  byId('review-button').addEventListener('click', showReviewWorkspace);
  byId('documents-button').addEventListener('click', showDocuments);
  byId('guide-button').addEventListener('click', showGuide);
  byId('settings-button').addEventListener('click', showSettings);
  byId('wallet-button').addEventListener('click', showWallet);
  byId('close-dialog').addEventListener('click', () => byId('dialog').close());

  window.addEventListener('dragenter', event => {
    if (!event.dataTransfer || !Array.from(event.dataTransfer.types).includes('Files')) return;
    event.preventDefault();
    dragDepth++;
    byId('drop-overlay').hidden = false;
  });
  window.addEventListener('dragover', event => {
    if (event.dataTransfer && Array.from(event.dataTransfer.types).includes('Files')) event.preventDefault();
  });
  window.addEventListener('dragleave', event => {
    if (!dragDepth) return;
    event.preventDefault();
    dragDepth--;
    if (!dragDepth) byId('drop-overlay').hidden = true;
  });
  window.addEventListener('drop', event => {
    if (!event.dataTransfer || !event.dataTransfer.files.length) return;
    event.preventDefault();
    dragDepth = 0;
    byId('drop-overlay').hidden = true;
    loadFile(event.dataTransfer.files[0]);
  });

  async function initialize() {
    byId('usage-button').addEventListener('click', refreshUsage);
    document.querySelectorAll('.rewrite-model-trigger').forEach(trigger => {
      trigger.addEventListener('click', () => {
        const wrapper = trigger.closest('.rewrite-action-menu');
        const menu = wrapper?.querySelector('.rewrite-model-menu');
        if (!state.billing?.enabled || !menu?.children.length) {
          runRewriteAction(wrapper?.dataset.rewriteAction);
          return;
        }
        if (!menu.hidden) {
          closeRewriteModelMenu();
          return;
        }
        closeRewriteModelMenu();
        activeModelMenuTrigger = trigger;
        menu.hidden = false;
        trigger.setAttribute('aria-expanded', 'true');
        menu.querySelector('[aria-checked="true"]')?.focus();
      });
    });
    document.querySelectorAll('.rewrite-model-menu').forEach(menu => {
      menu.addEventListener('click', event => {
        const option = event.target.closest('.rewrite-model-option');
        if (!option) return;
        const action = menu.closest('.rewrite-action-menu')?.dataset.rewriteAction;
        selectRewriteModel(option.dataset.modelId);
        runRewriteAction(action);
      });
      menu.addEventListener('keydown', event => {
        const options = Array.from(menu.querySelectorAll('.rewrite-model-option'));
        const currentIndex = options.indexOf(document.activeElement);
        if (!options.length) return;
        let nextIndex = currentIndex;
        if (event.key === 'ArrowDown') nextIndex = (currentIndex + 1 + options.length) % options.length;
        else if (event.key === 'ArrowUp') nextIndex = (currentIndex - 1 + options.length) % options.length;
        else if (event.key === 'Home') nextIndex = 0;
        else if (event.key === 'End') nextIndex = options.length - 1;
        else if (event.key === 'Escape') {
          event.preventDefault();
          closeRewriteModelMenu(true);
          return;
        } else return;
        event.preventDefault();
        options[nextIndex]?.focus();
      });
    });
    document.addEventListener('click', event => {
      if (!event.target.closest('.rewrite-action-menu')) closeRewriteModelMenu();
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && document.querySelector('.rewrite-model-menu:not([hidden])')) closeRewriteModelMenu(true);
    });
    window.setInterval(() => {
      if (!document.hidden && state.billing?.enabled) refreshWallet();
    }, 60_000);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && state.billing?.enabled) refreshWallet();
    });
    refreshUsage();
    await refreshWallet();
    const paymentResult = new URLSearchParams(window.location.search).get('payment');
    if (paymentResult) {
      history.replaceState(null, '', window.location.pathname + window.location.hash);
      notify(paymentResult === 'success' ? 'Payment confirmed. Your WordPI wallet is ready.' : 'Payment was not confirmed. No wallet credit was added.');
    }
    await openDatabase();
    let id;
    try { id = localStorage.getItem('ghostwriter-current-document'); } catch (_) {}
    let doc;
    if (id) {
      try { doc = await databaseRequest('readonly', store => store.get(id)); } catch (_) {}
    }
    state.document = doc && doc.sections && doc.sections.length ? doc : sampleDocument();
    state.selected = Math.min(state.document.selected || 0, state.document.sections.length - 1);
    render();
    await saveDocument(state.document);
    resumeJobs(state.document);
  }

  initialize();
})();
