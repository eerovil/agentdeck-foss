// The same controls in a chat, a Work and an opened row. Only a new asking gets
// new controls. An answer is never submitted by a redraw, reconnect or reload.
(function () {
  'use strict';
  var ns = window.AgentDeckChat, shelf = ns.AnswerShelf;
  var selector = '[data-answer-key]';
  var warning = 'This browser cannot keep the answer. Leave this page open.';
  var ELSEWHERE = 'Already answered or changed elsewhere. This answer was not sent.';
  // `item` is one request; the open questions are several of them in one form.
  function fields(item) { return Array.from(item.querySelectorAll('fieldset input')); }
  function say(item, words) { item.querySelector('[data-outcome]').textContent = words; }
  function busy(item, value) {
    item.busy = value || item.pending || !!item.closest('[data-unknown=true]') || !!item.querySelector('[data-winner]').textContent;
    item.querySelectorAll('[data-give]').forEach(function (button) { button.disabled = item.busy; });
    share(item.closest('form'));
  }
  function share(form) {
    var all = form && form.querySelector('[data-give-all]');
    if (all) all.disabled = Array.from(form.querySelectorAll(selector)).every(function (item) { return item.busy; });
  }
  function privateBox(item) { return item.hasAttribute('data-private-answer'); }
  function draft(item) {
    var values = [];
    fields(item).forEach(function (el) {
      if (el.checked || (el.type === 'text' && el.value)) values.push([el.name, el.value]);
    });
    if (values.some(function (pair) { return ns.hasSecret(pair[1]); })) return null;
    return {key: item.dataset.answerKey, chat: item.dataset.forChat, fields: values,
      prompt: Array.from(item.querySelectorAll('[data-asked]'), function (el) {
        return el.dataset.asked;
      }).join(' '), revision: ns.newId()};
  }
  function restore(item, row) {
    if (!row) return;
    item.revision = row.revision;
    if (row.spent) { busy(item, true); say(item, 'Answered.'); return; }
    fields(item).forEach(function (field) {
      var matches = row.fields.filter(function (pair) { return pair[0] === field.name; });
      if (field.type === 'text') field.value = matches.length ? matches[0][1] : '';
      else field.checked = matches.some(function (pair) { return pair[1] === field.value; });
    });
    hold(item, !!row.press);
    if (row.press) {
      say(item, 'Checking the answer…');
      ns.answerFate(row, function (result) { finish(item, row, result); });
    }
  }
  function hold(item, value) {
    item.pending = value;
    fields(item).forEach(function (field) { field.disabled = value; });
    busy(item, value);
  }
  function mount(item) {
    if (item.started) return;
    item.started = true;
    busy(item, false);
    if (privateBox(item)) return;
    try {
      var row = shelf.read(item.dataset.answerKey);
      if (row) restore(item, row);
      else if (shelf.importStep(item, fields(item))) save(item);
    } catch (_) { say(item, warning); }
  }
  function save(item) {
    if (privateBox(item)) return;
    var row = draft(item);
    if (!row) { say(item, 'Use the message box for /secret.'); return; }
    var previous = item.revision;
    item.revision = row.revision;
    item.saved = shelf.change(row.key, function (old) {
      if (old && (old.revision !== previous || old.spent || old.press)) {
        say(item, 'Another tab changed this answer. Check before sending.');
        return;
      }
      return row;
    }).catch(function () { say(item, warning); });
  }
  // One press for several questions leaves out those that were answered elsewhere. Only a
  // press that the deck has saved can tell.
  function leftOut(row, result) {
    return row.several && result.state !== 'never seen' && result.given && !result.given.includes(row.question);
  }
  function finish(item, row, result) {
    var delivered = ['read','taken'].includes(result.state);
    var refused = ['cancelled','not sent'].includes(result.state);
    if (leftOut(row, result)) { delivered = false; refused = true; result = {reason: ELSEWHERE}; }
    var words = delivered ? 'Answered.' : refused ? result.reason || 'Not sent.' :
      result.state === 'waiting' ? 'Waiting for the agent…' : 'Not known if the answer arrived. Do not send it again.';
    say(item, words);
    if (!delivered && !refused) return;
    if (delivered) item.closest('.chat-page')?.setAttribute('data-answered', '');
    if (refused) hold(item, false);
    if (privateBox(item)) {
      fields(item).forEach(function (el) { if (el.type === 'password') el.value = ''; });
      busy(item, delivered);
      if (delivered) answered(item);
      return;
    }
    shelf.change(row.key, function (old) {
      if (!old || old.press !== row.press) return;
      if (delivered) return {key: row.key, revision: row.revision, spent: true};
      delete old.press;
      return old;
    }).then(function () { busy(item, delivered); closed(); }).catch(function () { say(item, warning); });
  }
  // The box goes with its question. A private answer leaves no line, so this stays (#6799).
  function answered(item) {
    var chat = item.closest('[data-chat]') || document.querySelector('.chat-page');
    var slot = chat && chat.querySelector('[data-private-answered]');
    if (!slot) return;
    var note = document.createElement('p');
    note.textContent = 'Private answer given: ' + item.querySelector('legend span').textContent;
    slot.append(note);
  }
  // Keeps the press beside the draft before anything leaves, or gives nothing.
  async function claim(item, press) {
    var row = Object.assign({key: item.dataset.answerKey}, press);
    if (privateBox(item)) return row;
    var revision = item.revision, current = draft(item);
    if (!current) { say(item, 'Use the message box for /secret.'); return; }
    await item.saved;
    if (revision !== item.revision) return;
    try {
      row = await shelf.change(current.key, function (old) {
        if (old && (old.revision !== revision || old.spent || old.press)) return;
        return Object.assign(current, press, {question: item.querySelector('fieldset')?.dataset.question});
      });
    } catch (_) { say(item, warning); return; }
    if (!row) { say(item, 'Another tab changed or sent this answer.'); return; }
    item.revision = row.revision;
    return row;
  }
  async function submit(form, items, decision) {
    items = items.filter(function (item) { return !item.busy; });
    if (!items.length) return;
    items.forEach(function (item) { busy(item, true); });
    var press = {press: ns.newId(), at: Date.now()/1000, several: items.length > 1};
    var rows = [];
    for (var item of items) {
      var row = await claim(item, press);
      if (row) rows.push([item, row]);
      else busy(item, false);
    }
    if (!rows.length) return;
    var data = new FormData();
    form.querySelectorAll('[name=step]').forEach(function (el) { data.append('step', el.value); });
    rows.forEach(function (pair) {
      data.append('key', pair[0].dataset.answerKey);
      if (decision === 'accept') fields(pair[0]).forEach(function (el) {
        if (el.checked || !['radio', 'checkbox'].includes(el.type)) data.append(el.name, el.value);
      });
      hold(pair[0], true);
      say(pair[0], 'Sending answer…');
      pair[1].several = rows.length > 1;
    });
    data.set('decision', decision);
    data.set('press', press.press);
    function tell(result) { rows.forEach(function (pair) { finish(pair[0], pair[1], result); }); }
    try {
      var reply = await fetch(form.dataset.giveUrl, {method:'POST', body:data,
        headers:{'X-AgentDeck-Action-ID':press.press}, signal:AbortSignal.timeout(10000)});
      var result = await reply.json();
      if ([403,404,409,422].includes(reply.status) && typeof result.detail === 'string') {
        result = {state:'not sent', reason:result.detail};
      }
      tell(result);
      if (['read','taken','not sent','cancelled'].includes(result.state)) return;
    } catch (_) { tell({}); }
    rows.forEach(function (pair) {
      if (!privateBox(pair[0])) ns.answerFate(pair[1], function (result) { finish(pair[0], pair[1], result); });
    });
  }
  document.addEventListener('input', function (event) {
    var item = event.target.closest(selector);
    if (!item) return;
    var set = event.target.closest('fieldset');
    if (event.target.type === 'radio') {
      var other = set.querySelector('input[type=text]');
      if (other) other.value = '';
    } else if (event.target.type === 'text') {
      set.querySelectorAll('input[type=radio]').forEach(function (el) { el.checked = false; });
    }
    save(item);
  });
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches('form[data-answers]')) return;
    event.preventDefault();
    var button = event.submitter || form.querySelector('[type=submit]');
    if (!button || button.disabled) return;
    if (button.dataset.give) { submit(form, [button.closest(selector)], button.dataset.give); return; }
    var items = Array.from(form.querySelectorAll(selector)).filter(function (item) {
      return !item.busy && fields(item).some(function (el) { return el.checked || (el.type === 'text' && el.value.trim()); });
    });
    if (items.length) submit(form, items, 'accept');
    else say(form.querySelector(selector), 'Answer a question first.');
  }, true);
  // On a phone the message box is hidden while an answer is typed. Coming back at the press, it
  // would cover the button and take the press: the text keeps the focus until the press is done.
  document.addEventListener('mousedown', function (event) {
    if (event.target.closest('.chat-question button')) event.preventDefault();
  });
  document.addEventListener('click', function (event) {
    var button = event.target.closest('form[data-answers] .interaction-dismiss');
    if (button) submit(button.form, [button.closest(selector)], button.dataset.give);
  });

  function closed() {
    var slot = document.querySelector('[data-closed-answers]');
    if (!slot) return;
    var chat = slot.closest('[data-session-key]');
    if (!chat || chat.dataset.unknown) return;
    var rows;
    try { rows = shelf.list(chat.dataset.chat); } catch (_) { return; }
    slot.replaceChildren();
    rows.forEach(function (row) {
      if (chat.querySelector('[data-answer-key="' + CSS.escape(row.key) + '"]')) return;
      if (row.press) {
        ns.answerFate(row,function (result) {
          if (!['read','taken','not sent','cancelled'].includes(result.state) && !leftOut(row, result)) return;
          shelf.change(row.key,function (old) {
            if (!old || old.press !== row.press) return;
            if (['read','taken'].includes(result.state) && !leftOut(row, result)) return {spent:true};
            delete old.press;
            return old;
          }).then(closed);
        });
        return;
      }
      if (!row.fields.length) return;
      var text = row.fields.map(function (pair) { return pair[1]; }).join(', ');
      var note = document.createElement('p');
      note.textContent = 'Question changed or ended. ' + row.prompt + ' — ' + text + ' ';
      function button(label, move) {
        var control = document.createElement('button');
        control.type = 'button';
        control.textContent = label;
        control.onclick = function () {
          shelf.change(row.key,function (old) {
            if (!old || old.press || old.spent || old.revision !== row.revision) return;
            if (move) {
              var box = chat.querySelector('form[data-chat-box]');
              if (!box || !box.isConnected) return;
              var input = box.querySelector('textarea'), before = input.value;
              box.dispatchEvent(new CustomEvent('chat:add',{detail:{text:text}}));
              if (input.value === before) {
                input.value = (before ? before + '\n' : '') + text;
                input.dispatchEvent(new Event('input',{bubbles:true}));
              }
            }
            return {spent:true};
          }).then(closed);
        };
        note.append(control);
      }
      if (chat.querySelector('form[data-chat-box]')) button('Move to the message box',true);
      button('Hide',false);
      slot.append(note);
    });
  }
  ns.questions = function (chat, news) {
    if (news.trouble || news.unknown) {
      chat.dataset.unknown = 'true';
      chat.querySelectorAll(selector).forEach(function (form) {
        busy(form,true);
        if (!form.pending) say(form,'Cannot check the question now.');
      });
    } else if (chat.dataset.unknown && news.unknown === false) {
      delete chat.dataset.unknown;
      chat.querySelectorAll(selector).forEach(function (form) {
        if (form.pending) return;
        busy(form,false); say(form,'');
      });
    }
    chat.querySelectorAll('[data-panel]').forEach(function (slot) {
      var name = slot.dataset.panel;
      if (name === 'questions' && chat.dataset.unknown) return;
      if (!(name in news) || slot.lastPanel === news[name]) return;
      slot.lastPanel = news[name];
      if (['status', 'warning', 'account'].includes(name)) { slot.textContent = news[name]; return; }
      var template = document.createElement('template');
      template.innerHTML = news[name];
      var focus = document.activeElement;
      var focused = slot.contains(focus);
      template.content.querySelectorAll(selector).forEach(function (next) {
        var old = slot.querySelector('[data-answer-key="' + next.dataset.answerKey + '"]');
        if (!old || old.dataset.answerSession !== next.dataset.answerSession) return;
        var winner = old.querySelector('[data-winner]');
        var outcome = next.querySelector('[data-winner]').textContent;
        if (winner.textContent !== outcome) {
          winner.textContent = outcome;
          busy(old, old.pending);
        }
        var tips = next.querySelectorAll('[data-suggestion]');
        old.querySelectorAll('[data-suggestion]').forEach(function (el,i) { el.replaceWith(tips[i]); });
        next.replaceWith(old);
      });
      slot.replaceChildren(template.content);
      if (window.AgentDeckRows) AgentDeckRows.keepOpen(slot);
      slot.querySelectorAll('form[data-answers]').forEach(share);
      if (focused && focus.isConnected) focus.focus({preventScroll:true});
      if (window.htmx) htmx.process(slot);
    });
    if ('questions' in news || 'steps' in news) {
      closed();
      // A ticket of a map says where to go next once its question is answered (#3645).
      var next = chat.matches('[data-answered]') && !chat.querySelector('form[data-answers]') && chat.querySelector('[data-wm-next]');
      if (next) next.hidden = false;
      document.dispatchEvent(new Event('agentdeck:answers-changed'));
    }
  };
  function scan(root) {
    if (root.matches?.(selector)) mount(root);
    root.querySelectorAll?.(selector).forEach(mount);
    root.querySelectorAll?.('form[data-answers]').forEach(share);
  }
  new MutationObserver(function (changes) {
    changes.forEach(function (change) { change.addedNodes.forEach(scan); });
  }).observe(document.body,{childList:true,subtree:true});
  document.addEventListener('agentdeck:session-navigation', closed);
  window.addEventListener('storage',function () {
    document.querySelectorAll(selector).forEach(function (form) {
      if (privateBox(form) || form.contains(document.activeElement)) return;
      try { restore(form,shelf.read(form.dataset.answerKey)); } catch (_) { say(form,warning); }
    });
    closed();
  });
  scan(document);
  closed();
})();
