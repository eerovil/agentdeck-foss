// The box a message is written in (#6735). Its words are on the shelf from the first letter.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var NO_SECRET = 'Put /secret NAME VALUE on a separate line. Nothing was sent.';

  // `press(text, revision)` gives whether this tab was the one to send it.
  ns.Box = function (form, shelf, signal, press) {
    var input = form.querySelector('textarea');
    var says = form.querySelector('[data-chat-says]');
    var always = '';  // said whenever there is nothing else to say
    var revision, edited = false;
    var menu = form.querySelector('[data-chat-menu]');
    var submit = form.querySelector('[type=submit]');
    var files = [];
    var picker = form.querySelector('[data-chat-upload]');
    var attached = form.querySelector('[data-chat-files]');
    var options = JSON.parse(form.dataset.options || '{}');
    var next = JSON.parse(form.dataset.next || '{}');
    var question = form.querySelector('[data-chat-cost]');
    var wake = question.querySelector('[data-chat-wake]');
    var cost = wake.dataset.chatWake ? question : null;
    var waking = '';    // the stamp of a wake whose reply has not come
    var held = false;   // Enter was pressed meanwhile: these words go once the chat is awake
    var repository = form.querySelector('[data-chat-repository]');
    form.chatMounted = true;

    var pictures = {};  // of the images chosen on this page, by file id
    signal.addEventListener('abort', function () { Object.values(pictures).forEach(URL.revokeObjectURL); });

    function displayFiles() {
      attached.replaceChildren();
      files.forEach(function (item) {
        var preview = document.createElement('span'), remove = document.createElement('button');
        preview.className = 'paste-preview';
        preview.title = item.name;
        var shown = document.createElement(pictures[item.id] ? 'img' : 'span');
        if (pictures[item.id]) { shown.src = pictures[item.id]; shown.alt = item.name; }
        if (!pictures[item.id] || item.pending || item.failed) {
          preview.classList.add('file-attachment');
          shown = document.createElement('span');
          shown.className = 'attached-file-name';
          shown.textContent = (item.pending ? 'Uploading ' : item.failed ? 'Attach again: ' : '') + item.name;
        }
        remove.type = 'button';
        remove.className = 'paste-remove';
        remove.textContent = '×';
        remove.setAttribute('aria-label', 'Remove ' + item.name);
        remove.onclick = function () {
          edited = true;
          files = files.filter(function (file) { return file.id !== item.id; });
          revision = shelf.draft(input.value, files);
          displayFiles();
        };
        preview.append(shown, remove);
        attached.append(preview);
      });
    }

    async function upload(file) {
      if (ns.hasSecret(input.value) || ns.hasSecret(file.name)) { say(NO_SECRET); return; }
      var id = ns.newId();
      edited = true;
      if (/^image\/(png|jpe?g|gif|webp)$/.test(file.type)) pictures[id] = URL.createObjectURL(file);
      files = files.concat({id: id, name: file.name, pending: true});
      revision = shelf.draft(input.value, files);
      displayFiles();
      var failed = true;
      try {
        var response = await fetch('/sessions/' + encodeURIComponent(form.dataset.session) +
          '/uploads/' + id + '?name=' + encodeURIComponent(file.name), {
            method: 'PUT', body: file, signal: signal
          });
        failed = !response.ok;
        if (response.status === 413) say('Choose a file up to 100 MB.');
      } catch (_) { /* The file stays marked. */ }
      if (signal.aborted || !files.some(function (item) { return item.id === id; })) return;
      var finished = {id: id, name: file.name, failed: failed};
      files = files.map(function (item) { return item.id === id ? finished : item; });
      revision = shelf.completed(finished, revision);
      displayFiles();
    }

    picker.addEventListener('change', function () {
      Array.from(picker.files).forEach(upload);
      picker.value = '';
    }, {signal: signal});
    form.addEventListener('chat:file', function (event) { upload(event.detail); }, {signal: signal});
    input.addEventListener('paste', function (event) {
      if (!event.clipboardData.files.length) return;
      event.preventDefault();
      Array.from(event.clipboardData.files).forEach(upload);
    }, {signal: signal});

    form.addEventListener('chat:tools', function (event) {
      var place = form.querySelector('.composer-box');
      if (!place.hasAttribute('data-composer-autocomplete')) {
        place.querySelector('script').textContent = JSON.stringify(event.detail.commands || []);
        place.setAttribute('data-composer-autocomplete', '');
        form.dispatchEvent(new CustomEvent('htmx:load', {bubbles: true}));  // composer_autocomplete.js
      }
      if (!menu.querySelector('[data-chat-phrase]')) (event.detail.phrases || []).forEach(function (item) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'phrase-chip';
        button.dataset.chatPhrase = item.text;
        button.textContent = item.label;
        menu.querySelector('.phrase-menu-list').append(button);
        menu.hidden = false;
      });
    }, {signal: signal});

    function add(text) {
      edited = true;
      show(input.value.trim() ? input.value.replace(/\s+$/, '') + '\n\n' + text : text);
      revision = shelf.draft(input.value, files);
    }

    form.addEventListener('chat:preset', function (event) {
      if (cost && !confirm(cost.firstChild.textContent.trim())) return;
      press(event.detail, ns.newId(), [], cost ? {...options, wake: wake.dataset.chatWake} : options);
    }, {signal: signal});
    form.addEventListener('chat:add', function (event) {
      if (event.detail.text) add(event.detail.text);
    }, {signal: signal});
    // The ⋯ panel's form: a new session of this chat, or a handoff written by the old one.
    form.addEventListener('chat:next', function (event) {
      var asked = Object.assign({}, next, event.detail);
      if (!asked.handoff) {
        form.dispatchEvent(new CustomEvent('submit', {cancelable: true, detail: asked}));
        return;
      }
      if (input.value || files.length) { say('Send your draft or clear the box before handoff.'); return; }
      if (cost && !confirm('Wake this chat for a handoff? ' + cost.firstChild.textContent.trim())) return;
      delete asked.action;
      if (cost) asked.wake = wake.dataset.chatWake;
      press('', ns.newId(), [], asked);
    }, {signal: signal});
    form.addEventListener('click', function (event) {
      var button = event.target.closest('button');
      if (!button || button === submit) return;
      menu.open = false;
      if (button.hasAttribute('data-chat-continue') || button.hasAttribute('data-chat-wake')) {
        form.dispatchEvent(new CustomEvent('submit', {cancelable: true,
          detail: button.hasAttribute('data-chat-wake') ? {wake: button.dataset.chatWake} : next}));
        return;
      }
      if (button.hasAttribute('data-chat-shot') && !document.documentElement.classList.contains('app-screenshot')) {
        navigator.clipboard.read().then(async function (items) {
          for (var item of items) {
            var type = item.types.find(function (kind) { return kind.startsWith('image/'); });
            if (!type) continue;
            var blob = await item.getType(type);
            if (!signal.aborted) upload(new File([blob], 'clipboard.' + type.split('/')[1], {type: type}));
            return;
          }
          say('No image in the clipboard.');
        }).catch(function () { say('Could not read the clipboard. Paste or choose a file.'); });
      }
      else if (button.dataset.chatPhrase) {
        var empty = !input.value.trim() && !files.length;
        add(button.dataset.chatPhrase);
        if (empty) form.requestSubmit();
      }
    }, {signal: signal});
    form.addEventListener('mousedown', function (event) {
      if (event.target.closest('summary, button')) event.preventDefault();
    }, {signal: signal});

    function show(text) {
      input.value = text;
      grow();
    }

    // Browsers without `field-sizing`.
    function grow() {
      if (window.CSS && CSS.supports('field-sizing', 'content')) return;
      input.style.height = 'auto';
      input.style.height = input.scrollHeight + 'px';
    }

    function say(words) {
      says.textContent = words || always;
      says.hidden = !says.textContent;
    }

    function fromShelf() {
      var kept = shelf.read();
      edited = false;
      revision = kept.revision;
      files = kept.files;
      displayFiles();
      show(kept.draft);
    }

    input.addEventListener('input', function () {
      edited = true;
      held = false;
      say('');
      revision = shelf.draft(input.value, files);
      grow();
    }, {signal: signal});

    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      var text = input.value;
      var choice = event.detail;
      var asked = Object.assign({}, options, choice);
      if (cost && asked.action !== 'next') {
        if (!choice) {
          if (waking) held = true;
          else cost.hidden = false;
          return;
        }
      }
      if (cost) cost.hidden = true;
      if (repository) asked.repository = repository.value;
      if (!text.trim() && !files.length && asked.action !== 'next') return;
      if (files.some(function (f) { return f.failed || f.pending; })) {
        say('Wait for uploads or remove unfinished files and attach them again.');
        return;
      }
      if (ns.hasSecret(text) && !text.split('\n').some(function (line) {
        return /^\s*\/secret\s+\w+\s+\S/.test(line);
      })) { say(NO_SECRET); return; }
      if (ns.hasSecret(text) && !asked.action) asked.source = form.dataset.active;
      if (!revision) revision = shelf.draft(text, files);
      var sending = files;
      files = [];
      displayFiles();
      var spent = revision;
      edited = false;
      revision = '';
      show('');
      say('');
      var at = early && early.at;
      early = null;
      if (cost && asked.wake) waking = asked.wake;  // from here on a reply always ends it
      if (await press(text, spent, sending, asked, at)) return;
      waking = '';
      held = false;
      if (!input.value) fromShelf();
      say('These words were already sent from another tab.');
    }, {signal: signal});

    window.addEventListener('storage', function (event) {
      if (!shelf.isKey(event.key)) return;
      var theirs = shelf.read().revision !== revision;
      if (theirs && (shelf.wasSpent(revision) || !edited && document.activeElement !== input)) fromShelf();
    }, {signal: signal});

    var imported = shelf.importDraft(form.dataset.oldDraft, form.dataset.work, options.question,
      form.querySelector('[data-main-chat]') && form.dataset.session);
    var early = form.chatEarly;
    if (picker.files.length) picker.dispatchEvent(new Event("change"));
    if (input.value || files.length || (early && early.changed)) {
      revision = shelf.draft(input.value, files);
      grow();
    } else if (!early) {
      fromShelf();
      var initial = revision;
      imported.then(function () {
        if (!signal.aborted && initial === revision && shelf.read().revision !== initial) fromShelf();
      });
    }
    if (early) {
      submit.removeAttribute('aria-busy');
      submit.textContent = '↑';
      if (early.changed || early.target !== JSON.stringify(form.dataset) || files.length || Date.now() - early.at >= 10000 || ns.hasSecret(input.value)) {
        early = null;
        say('Check the message and press again.');
      } else queueMicrotask(function () { if (!signal.aborted) form.requestSubmit(); });
    }
    return {
      updateCost: function (previous, fresh) {
        if ((wake.dataset.chatWake || undefined) !== previous) return;
        var goes = held;
        waking = '';
        held = false;
        if (fresh === undefined) {  // not known if it woke: ask again, and leave what is asked
          if (goes) question.hidden = false;
          return;
        }
        question.hidden = !(goes && fresh);
        cost = fresh ? question : null;
        wake.dataset.chatWake = fresh ? fresh.stamp : '';
        if (fresh) question.firstChild.textContent = 'Wake this chat for ' + fresh.cost + '% of the week? ';
        else if (goes) queueMicrotask(function () { if (!signal.aborted) form.requestSubmit(); });
      },
      say: say,
      sayAlways: function (words) { always = words; say(''); },
      isEmpty: function () { return !input.value && !files.length; },
      restore: async function (id, automatic) {
        var before = revision;
        var restored = await shelf.restore(id, automatic, function (kept) {
          return !signal.aborted && before === revision && input.value === kept.draft && JSON.stringify(files) === JSON.stringify(kept.files);
        });
        if (restored && before === revision && !signal.aborted) fromShelf();
        return restored;
      },
      add: add
    };
  };
})();
